#!/usr/bin/env python3
"""
Cloud dashboard refresh (runs in GitHub Actions every 2h, 24/7).

Refreshes both:
  * Meta ad numbers (spend / leads / CPL / instSpend + daily graphs) via Windsor 'facebook'
  * Bookings + lead quality via the Apps Script BRIDGE (Google Sheets, read as Iryna)

Google Sheets no longer go through Windsor: Windsor mangled the tab names («фб3» -> cell FB3)
and its trial expires. The bridge is a Web App deployed on Iryna's own account, so it reads
exactly the sheets she already has access to. No sheet is ever made public.

Everything is defensive: if the sheet step fails, bookings are carried over from the
existing data.json and the Meta refresh still commits. Bookings are never zeroed on error.

Env vars (GitHub Actions secrets):
  WINDSOR_API_KEY  -> Meta ads (fallback, поки живий тариф Windsor)
  META_TOKEN       -> токен Meta Marketing API (60 днів); якщо заданий — Meta йде НАПРЯМУ
  SHEETS_URL       -> https://script.google.com/macros/s/.../exec
  SHEETS_KEY       -> shared secret checked by the bridge
Reads/writes ./data.json.
"""
import os, re, json, time, datetime, urllib.request, urllib.parse, urllib.error, sys, html
from zoneinfo import ZoneInfo

def _eu_zone(name, std_hours):
    """Справжній пояс (літній/зимовий час). На раннері є системна база zoneinfo; якщо
    її нема (Windows без tzdata) — фіксований зсув за правилом ЄС на поточну дату."""
    try:
        return ZoneInfo(name)
    except Exception:
        now = datetime.datetime.now(datetime.timezone.utc)
        def _last_sun(month):
            d = datetime.datetime(now.year, month, 31, 1, tzinfo=datetime.timezone.utc)
            return d - datetime.timedelta(days=(d.weekday() + 1) % 7)
        dst = _last_sun(3) <= now < _last_sun(10)
        return datetime.timezone(datetime.timedelta(hours=std_hours + (1 if dst else 0)))

API_KEY    = os.environ.get("WINDSOR_API_KEY", "").strip()
def _clean_secret(name):
    """Прибираємо пробіли/переноси і випадкові лапки — типова помилка при вставці в GitHub Secrets."""
    v = os.environ.get(name, "").strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        v = v[1:-1].strip()
    return v

SHEETS_URL = _clean_secret("SHEETS_URL")
if SHEETS_URL.endswith("/exec/"):
    SHEETS_URL = SHEETS_URL[:-1]
SHEETS_KEY = _clean_secret("SHEETS_KEY")
META_TOKEN = _clean_secret("META_TOKEN")
GRAPH_API  = "https://graph.facebook.com/v21.0"
ACCOUNT   = "873265084670144"
# Другий кабінет «Ad!new» (портфоліо hi_fu_rome_beauty) — кабінет співвласниці Наталі
# Владимирівни (НВ), з 16.09.2026. Meta-запити йдуть в ОБИДВА кабінети, рядки несуть
# account_id; кампанії нового кабінету отримують менеджера з суфіксом « НВ»
# («Саида НВ»), а мінська РК — окремого менеджера «Минск».
NEW_ACCOUNT = "990427180610562"
ACCOUNTS    = (ACCOUNT, NEW_ACCOUNT)
NB_SUFFIX   = " НВ"
NB_SEED     = {"16.09_Saida_Paris", "16.09_Minsk",
               "28.09_Instagram_повідомлення_Tanya", "27.09_Instagram_traffic_Tanya"}
NB_CAMPS    = set(NB_SEED)   # + назви кампаній нового кабінету, які віддала Meta
# РК, яка ПЕРЕЙШЛА до іншого менеджера: до дати — не наша (ліди Жені), з дати — Даника.
# Ключ = підрядок назви кампанії, значення = перша дата, з якої рахуємо.
CAMP_SINCE  = {"Женя_16.09_Дан": "2026-09-16"}
# РК, яка перейшла від одного НАШОГО менеджера до іншого (обидва періоди наші):
# ключ = підрядок назви РК, значення = (новий менеджер, перша його дата).
# Мага пішов — його РК з 27.09 веде Сюзанна (форму замінено на «...Сьюзанна»).
# Значення — (до, після, з дати) АБО список етапів [(менеджер, з дати), ...] для РК,
# що переходила кілька разів (перший етап з "0000").
# 23.10 Сюзанна пішла: РК «13.07.26_Paris_Maga» (тепер «…_Maga_Tanya») — Тані,
# «12.09.26_Paris_Сюзанна» (тепер «…_Сюзанна_Alissa») — Алисі; Сюзанні — по 22.10 включно.
CAMP_MOVE   = {"13.07.26_Paris_Maga":   [("Мага", "0000"), ("Сюзанна", "2026-09-27"), ("Таня", "2026-10-23")],
               "12.09.26_Paris_Danik":  [("Даник", "0000"), ("Сюзанна", "2026-09-24"), ("Алиса", "2026-10-23")],   # 24.09 форму Даника замінено на форму Сюзанни
               # ~04.10 РК перейменовано -> Meta віддає ВСЮ історію під новою назвою;
               # без цього ключа 12–23.09 Даника сідали Сюзанні (картка «вересень» 19 днів)
               "12.09.26_Paris_Сюзанна": [("Даник", "0000"), ("Сюзанна", "2026-09-24"), ("Алиса", "2026-10-23")],
               "Женя_16.09_Дан":        ("Даник", "Сюзанна", "2026-09-24"),   # (до, після, з дати)
               # ~14.10 Ірина зупинила Саиду: РК «9.07.26 Saida» перейменовано на «9.07.26 Alissa»,
               # ліди -> Алиса. Meta віддає ВСЮ історію під новою назвою: до 14.10 включно — Саида
               # (Ірина 15.10: «14.10 ще записи Саиді»), з 15.10 — Алиса
               "9.07.26 Alissa":        ("Саида", "Алиса", "2026-10-15"),
               "9.07.26 Saida":         ("Саида", "Алиса", "2026-10-15"),
               # кабінет НВ: РК Саиды з 15.10 веде Таня (окрема картка лід-форм)
               "16.09_Saida_Paris":     ("Саида НВ", "Таня НВ форми", "2026-10-15"),
               # 27.10 Каріна пішла, РК «18.09.26_Paris_Karina» перейменована на «…_Катя»:
               # Каріні — по 27.10 включно, Каті — з 28.10 (Ірина)
               "18.09.26_Paris_Karina": ("Карина", "Катя", "2026-10-28"),
               "18.09.26_Paris_Катя":   ("Карина", "Катя", "2026-10-28")}
DATE_FROM = "2026-06-20"
# справжній пояс Праги (літо +2 / зима +1): фіксований +2 після 25.10 зсував «сьогодні» на годину
TZ        = _eu_zone("Europe/Prague", 1)
TODAY     = datetime.datetime.now(TZ).date().isoformat()  # празька дата, щоб «Сьогодні» збігалося з «Оновлено» навіть уночі
DATA_FILE = "data.json"

LEAD_KW = {"Диана": "Prague_Diana", "Таня": "Tanya", "Алиса": "Alissa",
           "Саида": "Saida", "Даша": "Dasha",
           # Вика (Прага, з 12.08): РК «12_08_Prague_new» -> 17.08 перейменована в
           # «12_08_Prague_Vika». Meta віддає ІСТОРІЮ під ПОТОЧНОЮ назвою, тому тримаємо
           # обидві + ім'я — інакше при перейменуванні картка обнуляється.
           "Вика": ("Prague_new", "Prague_Vika", "Viktoria", "Vika"),
           # Мага ПЕРЕД Юліаною: її РК може містити "Barcelona"
           "Мага": ("Maga", "Мага"),
           "Юлиана": "Barcelona",
           # Сюзанна (Париж): РК «12.09.26_Paris_Danik» — 12–24.09 її вів Даник,
           # 24.09 форму замінено на «12.09.26_newParis_Сьюзанна», картку перейменовано
           "Сюзанна": ("Danik", "Данік", "Даник", "Сьюзанна", "Сюзанна", "Suzanna"),
           # Каріна (Париж, з 18.09): РК «18.09.26_Paris_Karina»
           "Карина": ("Karina", "Каріна", "Карина"),
           # Катя (Париж, з 28.10): та сама РК, перейменована на «18.09.26_Paris_Катя»
           "Катя": ("Катя", "Katya", "Katia")}

def camp_mgr(campaign, date, mgr):
    """Власник РК НА КОНКРЕТНУ ДАТУ. Повертає СТАРОГО менеджера до дати передачі
    і нового — з неї; classify() віддає поточного власника (для періодних агрегатів),
    тому тут не можна покладатись на mgr як на «старого»."""
    c = str(campaign or ""); d = str(date or "")[:10]
    for key, spec in CAMP_MOVE.items():
        if key in c:
            if isinstance(spec, list):                     # кілька передач поспіль
                if not d:
                    return spec[-1][0]
                owner = spec[0][0]
                for m_, since in spec:
                    if d >= since:
                        owner = m_
                return owner
            old_m, new_m, since = spec
            if not d:
                return new_m
            return new_m if d >= since else old_m
    return mgr

def camp_active_on(campaign, date):
    """False, якщо кампанія в CAMP_SINCE і дата раніша за дату передачі."""
    c = str(campaign or ""); d = str(date or "")[:10]
    for key, since in CAMP_SINCE.items():
        if key in c and d and d < since:
            return False
    return True

# --- Instagram-кампанії: окремі картки на дашборді -------------------------
# Ліди цих РК ідуть в Instagram Direct — їх немає ні в лід-формах Meta, ні в
# Google-таблиці. Витрати/CTR/частота тягнуться з Meta автоматично, а ліди й
# записи Ірина повідомляє вручну -> INST_MANUAL нижче.
INST_MGR_PARIS  = "Инста Париж"   # РК «на Саиду» (Saidu), Direct веде Алиса
INST_MGR_PRAGUE = "Инста Прага"

# {картка: {дата: {"l": ліди за день, "b": записи за день}}} — правиться руками.
# Инста Париж: ліди Meta рахує САМА (ліди з листування, action=lead) — вручну тільки записи!
# Инста Прага: Meta лідів не бачить (0) — вручну і ліди, і записи.
# Дата 01.07 = «за липень разом, дні невідомі»: рахується в «Липень» і «Весь час»,
# але не у «Вчора»/«7 днів» (чесніше, ніж вигадувати дні).
INST_MANUAL = {
    INST_MGR_PRAGUE: {"2026-07-01": {"l": 36, "b": 18}},   # факт адміністратора 03.08: липень 36 лідів / 18 записів
    INST_MGR_PARIS:  {"2026-07-01": {"l": 0, "b": 14}},    # факт адміністратора 03.08: 14 записів за липень (ліди авто з Meta)
}

# Фактичні записи від АДМІНІСТРАТОРА салону по місяцях (він рахує всі записи менеджера).
# Сайт показує їх окремою вкладкою «<Місяць> (факт)». Ключ = "YYYY-MM".
# Ручні числа мають ПРІОРИТЕТ над авто-фактом з реєстру (липень звірений з адміном 03.08).
FACT_BOOKINGS = {
    "2026-07": {"Диана": 151, "Даша": 56, "Таня": 114, "Саида": 86, "Мага": 20,
                "Алиса": 76, "Юлиана": 15, "Инста Прага": 18, "Инста Париж": 14},
}

# Реєстр адміністратора: щоденна таблиця «дата | таргетолог | админ | название инст |
# новые заявки | запись из новых | запись из старых | в запись всего | ...».
ADMIN_SS  = "1-KjfT3Q8kc3UEijfynV1Ha5PGlXeLUL_Iu9IWS4iyLA"
ADMIN_GID = "1593394532"
NB_ADMIN_SS  = "1JMTDqWIXaurzqDJeqiDymL37MTBtvB6wQNtIb98EHJg"   # «отчет Наталья Владимировна»
NB_ADMIN_GID = "450427268"                                        # лист «отчет фб»

# Instagram-РК нового кабінету (з 27.09): ціль «повідомлення/профіль», тому Meta НЕ
# віддає лідів (actions_lead = 0). Ліди й записи беремо з реєстру НВ — рядки
# таргетолога Ірини, адмін «Таня», «название инст» = @smas_lifting.paris_.
NB_INST_MGR   = "Таня НВ"
# Лід-форми кабінету НВ: РК «16.09_Saida_Paris» з 15.10 веде Таня (форма «14.10.26_Tanya_newParis_НВ»,
# сира fb3, CRM «Ирина НВ Таня»). Окрема картка — не плутати з Instagram-карткою «Таня НВ».
NB_FORM_TANYA = "Таня НВ форми"
NB_FORM_SINCE = "2026-10-15"   # Ірина 16.10: до 14.10 — Саида НВ, з 15.10 — Таня
REG_LEADS_MGR = (NB_INST_MGR,)   # кому ліди беруться з реєстру, а НЕ з Meta

def _admin_mgr(name):
    """«название инст» з реєстру -> менеджер дашборда. None = не наш/нерозпізнаний."""
    n = str(name or "").lower()
    if not n:
        return None
    if n.startswith("@"):
        return INST_MGR_PRAGUE if ("prague" in n or "praga" in n) else INST_MGR_PARIS
    if "диан" in n:                   return "Диана"     # «Лиды Прага Дианы» — ДО перевірки «прага»
    if "саида" in n:                  return "Саида"
    if "таня" in n:                   return "Таня"
    if "алиса" in n:                  return "Алиса"
    if "максим" in n or "мага" in n:  return "Мага"      # кампанія «Лиды Париж Максим» веде Мага
    if "яна" in n:                    return None        # Яна — менеджер іншого таргетолога
    if "сюзан" in n or "сьюзан" in n:  return "Сюзанна"
    if "даник" in n or "данік" in n:   return "Даник"
    if "карина" in n or "каріна" in n: return "Карина"
    if "катя" in n or "катерин" in n or "katya" in n: return "Катя"
    if "женя" in n:                   return None        # Женя — до 16.09 не наш; РК передана Данику
    if "юлиана" in n or "барселона" in n: return "Юлиана"
    if "вика" in n or "вікa" in n or "vika" in n: return "Вика"   # «Лиды Прага Вика» — НЕ Даша (грабля: серпень рахувався Даші)
    if "прага" in n:                  return "Даша"      # «Лиды Прага» без імені = Даша
    return None

def fetch_admin_fact():
    """Рядки таргетолога Ірини з реєстру адміністратора ->
    {"monthly": {"YYYY-MM": {mgr: записів}}, "daily": {mgr: {"YYYY-MM-DD": записів}},
     "unmapped": {назва: записів}} (нерозпізнані кампанії — щоб помітити нову)."""
    rows = fetch_sheet_rows(gid=ADMIN_GID, ss=ADMIN_SS)
    year = datetime.date.fromisoformat(TODAY).year   # дати в реєстрі без року (dd.mm)
    monthly, daily, unmapped, leads_daily = {}, {}, {}, {}
    for r in rows:
        if "ирин" not in str(r.get("таргетолог") or "").lower():
            continue
        m = re.match(r"(\d{1,2})\.(\d{1,2})$", str(r.get("дата") or "").strip())
        if not m:
            continue
        try:
            dt = datetime.date(year, int(m.group(2)), int(m.group(1)))
        except ValueError:
            continue
        tot = int(num(r.get("в_запись_всего")))
        mgr = _admin_mgr(r.get("название_инст"))
        if mgr is None:
            if tot:
                k = str(r.get("название_инст") or "?")
                unmapped[k] = unmapped.get(k, 0) + tot
            continue
        mk, ds = dt.isoformat()[:7], dt.isoformat()
        monthly.setdefault(mk, {})[mgr] = monthly.get(mk, {}).get(mgr, 0) + tot
        daily.setdefault(mgr, {})[ds] = daily.get(mgr, {}).get(ds, 0) + tot
    # реєстр НВ («отчет Наталья Владимировна»): рядки таргетолога Ірини по новому кабінету
    try:
        for r in fetch_sheet_rows(gid=NB_ADMIN_GID, ss=NB_ADMIN_SS):
            if "ирин" not in str(r.get("таргетолог") or "").lower():
                continue
            m = re.match(r"(\d{1,2})\.(\d{1,2})$", str(r.get("дата") or "").strip())
            if not m:
                continue
            try:
                dt = datetime.date(year, int(m.group(2)), int(m.group(1)))
            except ValueError:
                continue
            tot = int(num(r.get("всего_в_запись") or r.get("в_запись_всего")))
            lds = int(num(r.get("новые_заявки")))
            n = str(r.get("название_инст") or "").lower(); adm = str(r.get("админ") or "").lower()
            if "минск" in n or "minsk" in n or "алина" in adm:
                mgr = "Минск"
            elif "таня" in adm and n.startswith("@"):
                mgr = NB_INST_MGR      # @smas_lifting.paris_ — Instagram-РК, Direct веде Таня
            elif "париж" in n or "paris" in n:
                # «лиды Париж» / «сайт Париж» — лід-форми Саиды; з 15.10 РК веде Таня (рядки адміна Тані).
                # Записи Саиды по її старих лідах після 15.10 лишаються «Саида НВ».
                mgr = NB_FORM_TANYA if ("таня" in adm and dt.isoformat() >= NB_FORM_SINCE) else "Саида НВ"
            else:
                mgr = None
            if mgr is None:
                if tot:
                    unmapped["НВ:" + (n or "?")] = unmapped.get("НВ:" + (n or "?"), 0) + tot
                continue
            mk, ds = dt.isoformat()[:7], dt.isoformat()
            monthly.setdefault(mk, {})[mgr] = monthly.get(mk, {}).get(mgr, 0) + tot
            daily.setdefault(mgr, {})[ds] = daily.get(mgr, {}).get(ds, 0) + tot
            if lds:
                leads_daily.setdefault(mgr, {})[ds] = leads_daily.get(mgr, {}).get(ds, 0) + lds
    except Exception as e:
        print("  реєстр НВ FAIL ->", str(e)[:80])
    return {"monthly": monthly, "daily": daily, "unmapped": unmapped,
            "leadsDaily": leads_daily}


_ADMIN_FACT_CACHE = {}


def admin_fact():
    """fetch_admin_fact() один раз за прогін: потрібен і для лідів Instagram-РК
    (до побудови вузлів), і для факт-записів у кінці."""
    if "v" not in _ADMIN_FACT_CACHE:
        _ADMIN_FACT_CACHE["v"] = fetch_admin_fact()
    return _ADMIN_FACT_CACHE["v"]

# Нові менеджери: вузол у data.json створюється автоматично при першому запуску
MANAGER_BOOTSTRAP = {"Юлиана": {"city": "Барселона", "start": "2026-07-09"},
                     "Мага":   {"city": "Париж", "start": "2026-07-18"},
                     "Вика":   {"city": "Прага", "start": "2026-08-12"},
                     "Даник":  {"city": "Париж", "start": "2026-09-12"},
                     "Сюзанна": {"city": "Париж", "start": "2026-09-24"},
                     "Карина": {"city": "Париж", "start": "2026-09-18"},
                     "Катя":   {"city": "Париж", "start": "2026-10-28"},
                     "Саида НВ": {"city": "Париж", "start": "2026-09-16"},
                     NB_INST_MGR: {"city": "Париж", "start": "2026-09-27"},
                     NB_FORM_TANYA: {"city": "Париж", "start": NB_FORM_SINCE},
                     "Минск":  {"city": "Минск", "start": "2026-09-16"},
                     INST_MGR_PARIS:  {"city": "Париж", "start": "2026-06-20"},
                     INST_MGR_PRAGUE: {"city": "Прага", "start": "2026-06-20"}}

# Вимкнені менеджери (Ірина, 26.08): картка сіра і в кінці, дані лишаються.
MANAGER_OFF  = ("Вика",)
# Приховані зовсім (тимчасово, теж 26.08): сайт і бриф їх не показують,
# дані в data.json продовжують збиратись — розховати = прибрати звідси.
MANAGER_HIDE = ("Юлиана", "Вика", INST_MGR_PARIS, INST_MGR_PRAGUE)   # Вика схована 17.09 (не працює)
# Менеджер більше не працює: останній його день. Сайт ховає картку в періодах, що
# почались після цієї дати (жовтень, 7 днів…), а у «вересні» і «весь час» вона лишається.
MANAGER_END  = {"Мага": "2026-09-26", "Даник": "2026-09-23", "Сюзанна": "2026-10-22",   # їхні РК веде Сюзанна (CAMP_MOVE)
                "Карина": "2026-10-27",   # її РК з 28.10 веде Катя
                "Катя": "2026-10-31", "Саида": "2026-10-14", "Саида НВ": "2026-10-14", "Таня НВ": "2026-10-14"}   # Ірина 04.11: не працюють

# --- ROAS: середній чек (записи x чек / витрати; оцінка, бо запис != оплачена процедура) ---
# Курси до USD (валюта кабінету) — константи, онови за потреби.
EUR_USD = 1.17
CZK_USD = 0.047
BYN_USD = 0.33     # білоруський рубль (Мінськ): ~3.0 BYN за 1 USD
AVG_CHECK = {   # (сума, валюта). Париж/Барселона — ціна оферу в кампанії; Прага — «модельна» ціна.
    # Диана: з 18.07 акція для моделей 2999 Kč; Даша — теж 2999 Kč, «завжди був» (Ірина, 15.10).
    "Диана": (2999, "CZK"), "Даша": (2999, "CZK"),
    "Вика":  (2999, "CZK"),   # Прага, форма «...Viktoria_model» = модельна акція
    "Таня": (199, "EUR"), "Алиса": (159, "EUR"), "Саида": (159, "EUR"),
    "Юлиана": (199, "EUR"),
    "Мага":   (199, "EUR"),   # Париж; припущення = офер 199€, поправ, якщо інший
    "Даник":  (159, "EUR"),   # Париж, 12–23.09
    "Сюзанна": (159, "EUR"),  # Париж, з 24.09 (та сама РК, нова форма)
    "Карина": (159, "EUR"),   # Париж (з 18.09), офер 159€
    "Катя":   (159, "EUR"),   # Париж (з 28.10), та сама РК Каріни
    "Саида НВ": (159, "EUR"), # новий кабінет, оффер 159€ (бордо/тіффані 16.09)
    NB_FORM_TANYA: (159, "EUR"),  # ті самі креативи Саиды (159€ / фото 199€)
    NB_INST_MGR: (159, "EUR"),# Instagram-РК: 2 креативи 159€ (моделі) + 1 фото 199€
    "Минск":  (260, "BYN"),   # «для моделей» 260 BYN замість 430

    INST_MGR_PARIS: (159, "EUR"), INST_MGR_PRAGUE: (3990, "CZK"),
}

def check_usd_node(m):
    v = AVG_CHECK.get(m)
    if not v:
        return None
    amt, cur = v
    rate = {"EUR": EUR_USD, "CZK": CZK_USD, "BYN": BYN_USD, "USD": 1.0}[cur]
    return {"amount": amt, "cur": cur, "usd": round(amt * rate, 2)}

# Google Sheet manager tabs, read through the Apps Script bridge (gid = tab id in the sheet).
# If a tab can't be read, that manager's fetch fails softly and her bookings are carried over.
SHEET_ID = "1sOFTQ3NTeEEFrDbUjdl3p7Jhlx-Fk7duQhk43Rikxx8"
# Мага з 18.07 переїхала в головну таблицю: CRM-вкладка «Мага Ирина» (як у всіх),
# сира вкладка fb5 (див. RAW_GID) — стара вкладка в барселонській таблиці видалена.
# Значення: gid у головній таблиці АБО (ss, gid) — якщо менеджер в окремому файлі.
VIKA_SS = "1Tpxch9P2Jadj_33cLLxCaRqfamW8W_TUWfw7MJdmrpk"   # «Прага Вика» (з 12.08)
NB_SS    = "1Jn8NDRfLYz_STy0i6APDiMGu1Be9Qs9NU6af8_BHS4A"   # «Лиды НВ» (новий кабінет, з 16.09)
DANIK_SS = "11Gj4OiGCVMS3O1EDwnaD7MOd-6Qi2nTQifn0kkdiiK0"   # «Лиды админы тест» (Даник/Женя)
MANAGER_GID = {"Диана": "1178192251", "Таня": "1053387771",
               "Алиса": "36427361", "Саида": "2065248461", "Даша": "1406387900",
               "Мага": "1445117368",
               "Вика": (VIKA_SS, "994125991"),
               "Даник":    (DANIK_SS, "1617315944"),   # «Даник Ирина» (12–23.09)
               "Сюзанна":  (DANIK_SS, "1834098243"),   # «Сюзанна Ирина» (з 24.09)
               "Карина":   (DANIK_SS, "2128779218"),   # «Карина Ирина» (вкладка «Карина Вера» — чужа)
               "Катя":     (DANIK_SS, "1408066862"),   # «Катя Ирина» (з 28.10, РК Каріни)
               "Саида НВ": (NB_SS, "1779517428"),      # «Ирина НВ Париж»
               "Таня НВ форми": (NB_SS, "1694270372"),  # «Ирина НВ Таня» (з 15.10)
               "Минск":    (NB_SS, "2082198130")}      # «Минск Ирина НВ»

# НОВА таблиця «new Прага и Париж 2026» (з 05.09): менеджери переїхали сюди,
# але СТАРА ще жива — записи по старих лідах далі проставляються там.
# Читаємо ОБИДВІ; дублікати (нова = копія старої) дедупляться по (телефон, час),
# при дублі виграє рядок із записом (див. compute_bookings).
NEW_SS = "14ExTAs7xK6Dsfe-UxUP-4r3wLJK8Wb0jcCP7PscVq5I"
# сирі вкладки нової таблиці, які адмін ховає (htmlview їх не показує) — читаємо за назвою
NEW_HIDDEN_RAW = ("fb1", "fb2", "fb3", "fb5", "fb8", "fbS", "fbMI", "fbTI",
                  # 03.12.2026 адмін сховала живий експорт форми 6.11.26_Tanya_Paris і Noel-форми Тані
                  "6.11.26_Tanya_Paris (3)", "HNfb1")
# Менеджер переймає РК попередника: (від кого, з дати ліда). Ліди з цієї дати, що лишились
# у CRM-вкладці попередника, доливаються до власної вкладки наступника (MANAGER_GID);
# у наступника рахуються лише ліди з цієї дати.
MANAGER_TAKEOVER = {"Катя": ("Карина", "2026-10-28")}

# Додаткові CRM-вкладки менеджера: рядок = назва вкладки в ГОЛОВНІЙ таблиці,
# кортеж (ss, gid) = вкладка в іншій таблиці. Рядки доливаються до основної.
MANAGER_EXTRA_SHEETS = {
    "Алиса": ("Алиса Ирина модель", (NEW_SS, "1047608348"),    # модельна РК + нова табл.
              (NEW_SS, "1396345889")),                         # «Алиса Ирина новый год» (Noel-ліди, з 02.12)
    "Диана": ((NEW_SS, "493354310"),),
    "Даша":  ((NEW_SS, "836776554"),),
    "Таня":  ((NEW_SS, "1742565478"), (NEW_SS, "2118300075"),   # «Таня Ирина» + «Таня Ирина2»
              (NEW_SS, "1499537031")),                         # «Таня Ирина новый год» (Noel-ліди, з 02.12)
    "Саида": ((NEW_SS, "1421384863"),),
    "Мага":  ((NEW_SS, "2146418607"),),
}

def _remap_new_row(r):
    """Празькі вкладки нової таблиці мають «номер»/«дата» замість
    phone_number/created_time — зводимо до старих ключів, решта коду без змін."""
    if not str(r.get("phone_number") or "").strip():
        for k in ("номер", "номер_телефона", "телефон"):
            if str(r.get(k) or "").strip():
                r["phone_number"] = r[k]; break
    if not str(r.get("created_time") or "").strip():
        if str(r.get("дата") or "").strip():
            r["created_time"] = r["дата"]
    if not str(r.get("created_time") or "").strip():
        ph = re.sub(r"\D", "", str(r.get("phone_number") or ""))[-9:]
        if ph in NODATE_PATCH:
            r["created_time"] = NODATE_PATCH[ph]
    return r

# Разова латка збою авто-заливки 05.09.2026 (лежала ~07:30 05.09 - 08:20 06.09 Праги):
# празькі ліди донесені в CRM вручну БЕЗ дати (редагувати таблицю Ірина не може) —
# дати відновлено з вивантаження Центру лідів (празький час переведено в пояс
# вкладок -05:00). Застосовується ЛИШЕ до рядків, де своєї дати немає.
NODATE_PATCH = {
    "973710646": "2026-09-05T03:53:00-05:00",  # Валентина Мокринська (Диана)
    "723500025": "2026-09-05T04:33:00-05:00",  # Bobina Vašek Triskovi (Диана)
    "705685026": "2026-09-05T04:58:00-05:00",  # Petronela Gabčová (Диана)
    "737181095": "2026-09-05T09:26:00-05:00",  # Iveta Turková (Диана)
    "704704445": "2026-09-05T01:57:00-05:00",  # Niki Filipova (Даша)
    "724662309": "2026-09-05T02:29:00-05:00",  # Jana Chlupáčková (Даша)
    "603586067": "2026-09-05T04:06:00-05:00",  # Jana Janichová (Даша)
    "736431454": "2026-09-05T05:55:00-05:00",  # Monika Pinky (Даша)
    "606375050": "2026-09-05T07:32:00-05:00",  # Denise (Даша)
    "605881837": "2026-09-05T07:46:00-05:00",  # Jana Smolkova (Даша)
    "723136200": "2026-09-05T08:31:00-05:00",  # Veronika Tymrova (Даша)
    "730858984": "2026-09-05T08:33:00-05:00",  # Petra Vichrová (Даша)
    "799502393": "2026-09-05T09:39:00-05:00",  # Jana Křížová (Даша)
}

def _sheet_args(v):
    """gid або (ss, gid) -> kwargs для fetch_sheet_rows."""
    return {"ss": v[0], "gid": v[1]} if isinstance(v, (tuple, list)) else {"gid": v}
STATUS_FIELDS = ["первый_звонок", "первое_сообщение", "второй_звонок", "второе_сообщение",
                 "третий_звонок", "третье_сообщение", "третье_сообщение_",
                 "написал_на_whatsapp", "написал_на_whatsapp_1", "написал_на_whatsapp_2", "lead_status"]

def http_json(url, timeout=180):
    req = urllib.request.Request(url, headers={"User-Agent": "smas-dashboard-refresh"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)

def windsor(connector, fields, dfrom=None, dto=None, flt=None):
    """Generic Windsor REST call."""
    q = "api_key=%s&fields=%s" % (urllib.parse.quote(API_KEY),
                                  urllib.parse.quote(",".join(fields), safe=","))
    if dfrom: q += "&date_from=%s" % dfrom
    if dto:   q += "&date_to=%s"   % dto
    if flt:   q += "&filter=%s"    % urllib.parse.quote(json.dumps(flt))
    payload = http_json("https://connectors.windsor.ai/%s?%s" % (connector, q))
    return payload.get("data") or payload.get("result") or []

def graph_rows(fields, dfrom, dto):
    """Meta Marketing API insights -> рядки У ФОРМАТІ WINDSOR (ті самі ключі),
    щоб решта коду не змінювалась. level виводиться з полів; 'date' у полях =
    розбивка по днях (time_increment=1). БЕЗ 'date' — суми за період, тоді
    reach/frequency коректні (грабля: частоту не можна сумувати по днях).

    Денний зріз ріжеться на вікна: 24.08.2026 запит за 66 днів з time_increment=1
    почав стабільно вертати HTTP 500 code 1 / subcode 99 («забагато даних»), скрипт
    відкочувався на Windsor, а там від'єднаний FB-акаунт -> усі витрати ставали 0."""
    if "date" in fields:
        return _graph_daily_chunked(fields, dfrom, dto)
    return _graph_once(fields, dfrom, dto)

# 21.10.2026: Meta віддає spend = 0 у КОЖНОМУ рядку, якщо в запиті з time_increment=1
# більше одного дня (будь-який рівень; ліди правильні). Запит за ОДИН день — правильний.
# Але ~300 поденних запитів за прогін Meta обрізає (далі HTTP 400 на ад-сетах/оголошеннях).
# Тому: кеш денних рядків у файлі; поденно перепитуємо лише останні DAILY_REFRESH_DAYS днів
# + до DAILY_MAX_FETCH старих днів, яких у кеші ще нема. Дні, що не отримались, — у
# DAILY_MISSING (main() і adsHist беруть їх зі старого data.json, а не нулі).
DAILY_CACHE_FILE   = "meta_daily_cache.json"
DAILY_REFRESH_DAYS = 7
DAILY_MAX_FETCH    = 20
DAILY_MISSING      = set()
_DAILY_CACHE       = {}

def _daily_cache():
    if not _DAILY_CACHE:
        try:
            with open(DAILY_CACHE_FILE, encoding="utf-8") as f:
                _DAILY_CACHE.update(json.load(f))
        except (OSError, ValueError):
            _DAILY_CACHE["_"] = {}
    return _DAILY_CACHE

def save_daily_cache():
    c = {k: v for k, v in _DAILY_CACHE.items() if k != "_"}
    cutoff = (datetime.date.fromisoformat(TODAY) - datetime.timedelta(days=200)).isoformat()
    for sig in c:
        c[sig] = {d: rows for d, rows in c[sig].items() if d >= cutoff}
    with open(DAILY_CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, separators=(",", ":"))

def _graph_daily_chunked(fields, dfrom, dto, span=1):
    from concurrent.futures import ThreadPoolExecutor
    sig = ",".join(sorted(fields))
    cache = _daily_cache().setdefault(sig, {})
    d1 = datetime.date.fromisoformat(dfrom); d2 = datetime.date.fromisoformat(dto)
    fresh_from = (datetime.date.fromisoformat(TODAY) - datetime.timedelta(days=DAILY_REFRESH_DAYS - 1)).isoformat()
    days = []
    cur = d1
    while cur <= d2:
        days.append(cur.isoformat()); cur += datetime.timedelta(days=1)
    need = [d for d in days if d >= fresh_from]
    missing_old = sorted((d for d in days if d < fresh_from and d not in cache), reverse=True)
    need += missing_old[:DAILY_MAX_FETCH]
    def one(d):
        try:
            return d, _graph_split(fields, datetime.date.fromisoformat(d), datetime.date.fromisoformat(d)), None
        except Exception as e:
            return d, None, str(e)[:200]
    errs = []
    with ThreadPoolExecutor(max_workers=3) as ex:
        for d, rows, err in ex.map(one, need):
            if rows is None:
                errs.append((d, err))
            else:
                cache[d] = rows
    out = []
    for d in days:
        if d in cache:
            out += cache[d]
            # дні з кешу не проходять через _graph_once, а NB_CAMPS наповнюється саме там:
            # РК НВ, що крутилась лише в старіші дні, класифікувалась як чужа
            # (27.10: «2.10_Instagram_повідомлення_Tanyа» $169 пішла в «Инста Париж» замість «Таня НВ»)
            for r in cache[d]:
                if str(r.get("account_id")) == NEW_ACCOUNT and r.get("campaign"):
                    NB_CAMPS.add(str(r.get("campaign")))
        else:
            DAILY_MISSING.add(d)
    print("  graph поденно [%s]: запитано %d дн., з кешу %d, бракує %d%s"
          % (sig[:40], len(need) - len(errs), len([d for d in days if d in cache]) - (len(need) - len(errs)),
             len([d for d in days if d not in cache]),
             (" | помилки: %s" % errs[:2]) if errs else ""))
    return out

def _graph_split(fields, a, b):
    """Одне вікно; при «забагато даних» ділимо навпіл, поки не пройде."""
    try:
        return _graph_once(fields, a.isoformat(), b.isoformat())
    except RuntimeError as e:
        if "HTTP 500" not in str(e) or a == b:
            raise
        mid = a + (b - a) // 2
        print("  graph: вікно %s..%s завелике, ділю навпіл" % (a, b))
        return _graph_split(fields, a, mid) + _graph_split(fields, mid + datetime.timedelta(days=1), b)

def _graph_once(fields, dfrom, dto):
    level = "ad" if "ad_id" in fields else ("adset" if "adset_id" in fields else "campaign")
    daily = "date" in fields
    api_fields = ["campaign_name", "spend", "impressions", "clicks", "reach", "actions"]
    if level in ("adset", "ad"):
        api_fields += ["adset_id", "adset_name"]
    if level == "ad":
        api_fields += ["ad_id", "ad_name"]
    params = {"level": level, "fields": ",".join(api_fields),
              "time_range": json.dumps({"since": dfrom, "until": dto}),
              "limit": "500", "access_token": META_TOKEN}
    if daily:
        params["time_increment"] = "1"
    out = []
    for acct in ACCOUNTS:
      url = "%s/act_%s/insights?%s" % (GRAPH_API, acct, urllib.parse.urlencode(params))
      while url:
        try:
            payload = http_json(url)
        except urllib.error.HTTPError as e:
            body = ""
            try: body = e.read().decode("utf-8", "replace")[:300]
            except Exception: pass
            if acct != ACCOUNT:
                # другий кабінет впав (права/токен) — не валимо головний
                print("  graph (кабінет %s) FAIL -> пропускаю: HTTP %s" % (acct, e.code)); break
            raise RuntimeError("graph HTTP %s: %s" % (e.code, body))
        for r in payload.get("data", []):
            leads = 0
            for a in (r.get("actions") or []):
                if a.get("action_type") == "lead":
                    leads += int(float(a.get("value") or 0))
            if acct == NEW_ACCOUNT and r.get("campaign_name"):
                NB_CAMPS.add(str(r.get("campaign_name")))
            row = {"account_id": acct, "campaign": r.get("campaign_name"),
                   "spend": r.get("spend"), "impressions": r.get("impressions"),
                   "clicks": r.get("clicks"), "reach": r.get("reach"),
                   "actions_lead": leads,
                   "adset_id": r.get("adset_id"), "adset_name": r.get("adset_name"),
                   "ad_id": r.get("ad_id"), "ad_name": r.get("ad_name")}
            if daily:
                row["date"] = r.get("date_start")
            out.append(row)
        url = (payload.get("paging") or {}).get("next")
    return out

META_SOURCE = {"used": "windsor"}   # що реально спрацювало в цьому запуску (пишеться в data.json)

def meta_rows(fields, dfrom, dto):
    """Одна точка доступу до Meta: Graph API напряму (якщо є META_TOKEN),
    інакше Windsor. Формат рядків однаковий."""
    if META_TOKEN:
        try:
            return graph_rows(fields, dfrom, dto)
        except Exception as e:
            print("  graph FAIL -> windsor:", str(e)[:200])
    return windsor("facebook", fields, dfrom, dto)

def phone9(p):
    d = "".join(c for c in str(p or "") if c.isdigit())
    return d[-9:] if len(d) >= 9 else ""

def acct_ok(r):
    a = str(r.get("account_id", ""))
    return any(x in a for x in ACCOUNTS) if a else True

def rate_metrics(imp, clicks, spend, reach):
    """CTR/CPM/частоту рахуємо із сум — це коректно, на відміну від усереднення Meta."""
    return {
        "ctr":  round(clicks / imp * 100, 2) if imp else None,
        "cpm":  round(spend / imp * 1000, 2) if imp else None,
        "freq": round(imp / reach, 2)        if reach else None,
        "impr": int(imp), "clicks": int(clicks),
    }

# ---------------- META ----------------
# Кирилиця, що виглядає як латиниця. 06.10: РК «2.10_Instagram_повідомлення_Tanyа» мала
# кириличну «а» в кінці — ключ «Tanya» не збігся, і кампанія ($71 за тиждень) зникла з
# дашборда зовсім. Тепер назву й ключі порівнюємо ще й після заміни таких літер.
_HG = str.maketrans("аеорсухі", "aeopcyxi")

def _hg(s):
    return str(s or "").lower().translate(_HG)

def _kw_in(kws, c):
    cl, ch = c.lower(), _hg(c)
    return any(k.lower() in cl or _hg(k) in ch for k in kws)

def classify(campaign):
    c = campaign or ""
    # кампанії НОВОГО кабінету (НВ): «Минск» -> окремий менеджер, решта -> «<менеджер> НВ»
    if c in NB_CAMPS:
        cl0 = _hg(c)
        if "minsk" in cl0 or "минск" in c.lower() or "мінськ" in c.lower():
            return ("lead", "Минск")
        # лід-форми Тані в НВ (31.10 нова РК «31.10_Tanya_Paris») — не Instagram-картка «Таня НВ»
        if "instagram" not in cl0 and _kw_in(("Tanya", "Таня"), c):
            return ("lead", NB_FORM_TANYA)
        for m, kw in LEAD_KW.items():
            if _kw_in(kw if isinstance(kw, tuple) else (kw,), c):
                return ("lead", camp_mgr(c, TODAY, m + NB_SUFFIX))   # РК могла перейти (CAMP_MOVE)
        return (None, None)
    # Instagram-РК — без урахування регістру: «1.10_Instagram_профіль_Paris» з великою I
    # раніше не ловилась і її витрати ($42 за 01–05.10) не потрапляли нікуди
    ch = _hg(c)
    is_inst = ("_inst" in ch) or ("instagram" in ch) or ("saidu" in ch)
    if is_inst:
        if "prague" in ch:
            return ("inst", INST_MGR_PRAGUE)
        return ("inst", INST_MGR_PARIS)
    for m, kw in LEAD_KW.items():
        if _kw_in(kw if isinstance(kw, tuple) else (kw,), c):
            # РК могла перейти до іншого менеджера — періодні агрегати віддаємо новому
            return ("lead", camp_mgr(c, TODAY, m))
    return (None, None)

def meta_token_info():
    """Стан токена Meta для алерта на дашборді/в брифі: чи валідний і коли закінчується.
    debug_token приймає сам user-токен як access_token — app-токен не потрібен.
    Протухлий токен дає HTTP 400 -> valid=False; expires_at=0 = безстроковий (system user)."""
    if not META_TOKEN:
        return {"valid": False, "expires": None, "daysLeft": None, "note": "META_TOKEN не заданий"}
    try:
        url = "%s/debug_token?%s" % (GRAPH_API, urllib.parse.urlencode(
            {"input_token": META_TOKEN, "access_token": META_TOKEN}))
        d = http_json(url).get("data") or {}
        exp = int(d.get("expires_at") or 0)
        iso = datetime.datetime.fromtimestamp(exp, TZ).replace(microsecond=0).isoformat() if exp else None
        days = int((exp - time.time()) // 86400) if exp else None
        info = {"valid": bool(d.get("is_valid")), "expires": iso, "daysLeft": days,
                "note": (d.get("error") or {}).get("message")}
    except Exception as e:
        info = {"valid": False, "expires": None, "daysLeft": None, "note": str(e)[:200]}
    print("meta token:", "valid" if info["valid"] else "INVALID", "| expires", info["expires"],
          "| days left", info["daysLeft"], ("| " + info["note"]) if info.get("note") else "")
    return info

def fetch_meta():
    if META_TOKEN:
        try:
            rows = graph_rows(["date", "account_id", "campaign", "spend", "actions_lead"],
                              DATE_FROM, TODAY)
            if rows:
                print("meta source: GRAPH API | rows:", len(rows))
                META_SOURCE["used"] = "graph"
                return rows
            print("graph api returned 0 rows -> falling back to windsor")
        except Exception as e:
            print("graph api failed -> falling back to windsor:", str(e)[:300])
    if not API_KEY:
        sys.exit("ERROR: no META_TOKEN worked and WINDSOR_API_KEY is not set")
    fields = "date,account_id,campaign,spend,actions_lead"
    last_err = None
    for connector in ("facebook", "all"):
        url = ("https://connectors.windsor.ai/%s?api_key=%s&date_from=%s&date_to=%s&fields=%s"
               % (connector, urllib.parse.quote(API_KEY), DATE_FROM, TODAY, fields))
        try:
            payload = http_json(url)
            rows = payload.get("data") or payload.get("result") or []
            if rows:
                print("meta connector:", connector, "| rows:", len(rows))
                return rows
            last_err = "connector '%s' returned 0 rows" % connector
            print(last_err)
        except urllib.error.HTTPError as e:
            body = ""
            try: body = e.read().decode("utf-8", "replace")[:300]
            except Exception: pass
            last_err = "HTTP %s on '%s': %s" % (e.code, connector, body); print(last_err)
        except Exception as e:
            last_err = "error on '%s': %s" % (connector, e); print(last_err)
    sys.exit("ERROR fetching Meta -> " + str(last_err))

def num(x):
    try: return float(x)
    except (TypeError, ValueError): return 0.0

def daterange(start, end):
    s = datetime.date.fromisoformat(start); e = datetime.date.fromisoformat(end)
    out = []; d = s
    while d <= e:
        out.append(d.isoformat()); d += datetime.timedelta(days=1)
    return out

# ---------------- BOOKINGS (Google Sheet) ----------------
def _book_date_cell(r):
    """Значення колонки дати запису. Назва в різних таблицях різна:
    «дата_и_время_записи», у Вики — «[merged]_дата_и_время_записи»."""
    for k, v in r.items():
        if "дата_и_время_записи" in str(k):
            s = str(v or "").strip()
            if s not in ("", "0", "-", "—", "None"):
                return s
    return ""

def is_booked(r):
    if _book_date_cell(r):
        return True
    for sf in _status_keys(r):
        s = str(r.get(sf) or "").lower()
        if "отказ" in s or re.search(r"не\s*удобн", s):   # «не удобны даты для записи» = відмова (Мінськ 17.09)
            continue
        if "другом мест" in s:    # «записана в другом месте» — запис не в нашій клініці (Ірина, 05.10)
            continue
        # «запис» ловить усі форми: «запись», «записана», «записалась» (і одруківки).
        # Заперечення й «уже запис…» (людину вже записав ІНШИЙ таргетолог — правило Ірини)
        # ВИРІЗАЄМО з тексту, а не відкидаємо всю клітинку: якщо ПІСЛЯ цього лишилось
        # «запис» — це вже НОВИЙ запис Ірини, і він рахується
        # (статуси в різних колонках і так перевіряються незалежно: «Уже записана»
        #  в одній колонці + «Запись» у наступній = рахується).
        for n in ("не запис", "без запис", "уже запис", "для запис"):
            s = s.replace(n, "")
        if "запис" in s:
            return True
    return False

def _book_date(r):
    """Дата САМОГО ЗАПИСУ з «дата_и_время_записи» (для аудиту: адміністратор рахує
    записи по цій даті, а дашборд — по даті створення ліда). None = не розпарсилось."""
    s = _book_date_cell(r)
    if not s:
        return None
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)          # ISO 2026-07-29
    if m:
        try: return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError: return None
    m = re.search(r"(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?", s)   # 29.07 / 29.07.26 / 29/07/2026
    if m:
        y = m.group(3)
        y = int(y) if y else datetime.date.fromisoformat(TODAY).year
        if y < 100: y += 2000
        try: return datetime.date(y, int(m.group(2)), int(m.group(1)))
        except ValueError: return None
    return None

# --- lead quality ------------------------------------------------------------
# Воронка ліда: НЕЦІЛЬОВИЙ -> БЕЗ РЕАКЦІЇ -> ЛІКВІД (вийшов на контакт) -> ЗАПИС
#
# НЕЦІЛЬОВІ  = не те місто / сміттєвий номер / дубль / випадковий  -> проблема ТАРГЕТИНГУ (гео, аудиторія)
# БЕЗ РЕАКЦІЇ = людина лишила номер, але не прочитала / не взяла слухавку / ігнорує
#               -> це НЕ вина менеджера, це якість трафіку: креатив/офер тягне незацікавлених
# ЛІКВІД      = все інше (діалог, думає, відмова, запис) — людина реально відреагувала
BAD_KW    = ["не из париж", "не из праг", "не з париж", "не з праг", "не из город",
             "не из барсел", "не з барсел", "случайно",
             "номер не существует", "нет ватсап", "нет whatsapp", "повтор номера"]
NORESP_KW = ["не прочитано", "игнор", "не взял", "не отвеч", "не отв",
             "не вышел в диалог", "не вышла в диалог"]

def _status_keys(r):
    """Колонки статусів: STATUS_FIELDS + будь-яка колонка з «звонок/сообщени/whatsapp»
    без «время» (у нових таблицях заголовки інші: «первый звонок/ сообщение»,
    «первое сообщение » з пробілом тощо)."""
    ks = [k for k in STATUS_FIELDS if k in r]
    for k in r.keys():
        kl = str(k).lower()
        if k in ks or "врем" in kl:
            continue
        if "звонок" in kl or "сообщени" in kl or "whatsapp" in kl or "ватсап" in kl:
            ks.append(k)
    return ks

def _statuses(r):
    return " | ".join(str(r.get(sf) or "") for sf in _status_keys(r)).lower()

def _last_status(r):
    """Останній непорожній статус = поточний стан ліда."""
    vals = [str(r.get(sf) or "").strip() for sf in _status_keys(r)]
    vals = [v for v in vals if v and v not in ("0", "-", "—")]
    return vals[-1].lower() if vals else ""

def is_bad(r):
    # нецільовий — це термінальна позначка, шукаємо в будь-якому статусі
    s = _statuses(r); return any(k in s for k in BAD_KW)

def is_noresp(r):
    # без реакції — дивимось ПОТОЧНИЙ стан (останній статус), бо менеджер міг дотиснути пізніше
    s = _last_status(r); return any(k in s for k in NORESP_KW)

def _norm_header(h):
    """«Дата и время записи» -> «дата_и_время_записи» (як це робив Windsor)."""
    return str(h).strip().lower().replace(" ", "_")

def _strip_id_prefix(v):
    """Google Sheets лід-експорт пише 'as:12345', 'ag:12345', 'p:+33...'. Знімаємо префікс."""
    s = str(v or "").strip()
    if len(s) > 1 and ":" in s[:4]:
        s = s.split(":", 1)[1]
    return s.strip()

_SHEET_CACHE = {}

BRIDGE_TIMEOUT = 60   # с на одну спробу читання вкладки через Apps Script-міст

def fetch_sheet_rows(gid=None, ss=None, sheet=None):
    """Читає вкладку через Apps Script-міст (за gid або за НАЗВОЮ вкладки, з
    будь-якої таблиці, до якої Ірина має доступ). Повертає список dict-ів з
    нормалізованими ключами заголовків — тобто те саме, що раніше віддавав Windsor."""
    ss = ss or SHEET_ID
    ck = (ss, gid, sheet)
    if ck in _SHEET_CACHE:
        return _SHEET_CACHE[ck]
    if not SHEETS_URL or not SHEETS_KEY:
        raise RuntimeError("SHEETS_URL / SHEETS_KEY не задані")
    url = "%s?key=%s&ss=%s" % (SHEETS_URL, urllib.parse.quote(SHEETS_KEY), ss)
    if sheet:
        url += "&sheet=%s" % urllib.parse.quote(sheet)
    else:
        url += "&gid=%s" % gid
    # міст інколи флейкає (разові 5xx/timeout, а 14.09 — серія HTML-404 від Google
    # на ~хвилину) — до 5 спроб з наростаючою паузою 3/6/12/24 с (~45 с), щоб один
    # збій не лишав менеджера без записів/якості (і ад-сети без атрибуції) на цілий цикл
    payload = None; last_err = None
    for _att in range(5):
        try:
            # 30.11: сам doGet моста виконується за 1–5 с, але Google інколи не віддає відповідь —
            # клієнт чекав повні 180 с на КОЖНУ таку спробу (проміжки ~3 хв 08 с у Executions),
            # прогони йшли 33–36 хв і висіли годинами. 60 с з запасом покривають найбільші вкладки.
            payload = http_json(url, timeout=BRIDGE_TIMEOUT)   # Apps Script віддає 302 -> urllib йде за ним сам
            break
        except urllib.error.HTTPError as e:
            body = ""
            try: body = e.read().decode("utf-8", "replace")[:300]
            except Exception: pass
            last_err = RuntimeError("HTTP %s: %s" % (e.code, body))
        except Exception as e:
            last_err = e
        if _att < 4:
            time.sleep(3 * (2 ** _att))
    if payload is None:
        raise last_err
    if isinstance(payload, dict) and payload.get("error"):
        if payload["error"] == "forbidden":
            raise RuntimeError("bridge: forbidden — секрет SHEETS_KEY (%d символів) не збігається "
                               "з const KEY в Apps Script" % len(SHEETS_KEY))
        raise RuntimeError("bridge: %s" % payload["error"])

    headers = [_norm_header(h) for h in (payload.get("headers") or [])]
    rows = []
    for raw in (payload.get("rows") or []):
        d = {}
        for i, h in enumerate(headers):
            if h and i < len(raw):
                # дублікати заголовків (у Вики три колонки «написал на WhatsApp»):
                # НЕ затираємо вже заповнене значення порожнім дублем
                if h in d and str(raw[i] or "").strip() == "":
                    continue
                d[h] = raw[i]
        rows.append(d)
    _SHEET_CACHE[ck] = rows
    return rows

# ---------------- БАРСЕЛОНА (Юлиана) ----------------
# Окрема таблиця. Сирі вкладки фб3/fb. = атрибуція лідів до ad_id/adset_id
# (для таблиць ад-сетів/креативів). Кампанії Ірини звуться "Yaliana"
# (Вірині — "Yuliana", інша буква, чужий кабінет).
BARCA_SS        = "1yabb6jwu15n8N9CBTdWk3ypzvc6mkldclpAu5nNpVVg"
# ПРАВИЛО ІРИНИ (17.07): її ліди/записи = вкладка «Юлиана Ирина», і тільки вона.
# «Де у моїй вкладці написано запис — то мій запис». Жодної атрибуції по кампаніях
# для записів; вкладка Віри більше не читається.
BARCA_IRYNA_SHEET = "Юлиана Ирина"
BARCA_RAW_SHEETS = ("фб3", "fb.")    # сирі вкладки з ad_id (ліди задвоєні між ними — дедуп по телефону)
BARCA_CAMP_KW   = ("yaliana",)
BARCA_MGR       = "Юлиана"

def _barca_phone(r):
    # телефон лежить то в número_de_teléfono, то в phone_number — беремо що є
    return r.get("número_de_teléfono") or r.get("phone_number")

def fetch_barcelona_raw(extra_camps=frozenset()):
    """{phone9: {m, ad_id, adset_id, ad, adset}} — прив'язка телефону до ad_id/adset_id
    по рядках кампаній Ірини (Yaliana) у сирих вкладках. Використовується ТІЛЬКИ для
    таблиць ад-сетів/креативів; чиї ліди й записи — вирішує вкладка «Юлиана Ирина»."""
    out = {}
    for name in BARCA_RAW_SHEETS:
        for r in fetch_sheet_rows(ss=BARCA_SS, sheet=name):
            camp = str(r.get("campaign_name") or "")
            cl = camp.lower()
            if not (any(k in cl for k in BARCA_CAMP_KW) or (camp and camp in extra_camps)):
                continue
            ph = phone9(_barca_phone(r))
            if not ph:
                continue
            out[ph] = {"m": BARCA_MGR,
                       "ad_id": _strip_id_prefix(r.get("ad_id")),
                       "adset_id": _strip_id_prefix(r.get("adset_id")),
                       "ad": str(r.get("ad_name") or ""),
                       "adset": str(r.get("adset_name") or "")}
    return out

def _iryna_row(r):
    t = str(r.get("таргетолог") or "").strip().lower()
    return ("ирина" in t) or t == ""

def _tally_manager(rows, today, phone_of, row_ok):
    """Акумулює метрики одного менеджера. phone_of(r) -> сирий телефон
    (для дедупу і join), row_ok(r) -> чи рахуємо цей лід як лід Ірини."""
    seen = {}
    for r in rows:
        seen[(str(phone_of(r)), str(r.get("created_time")))] = r
    yest = today - datetime.timedelta(days=1)
    # Періоди — ЛИШЕ ЗАКРИТІ ДНІ (Ірина, 18.10): 3/7 днів = три/сім днів до вчора включно,
    # «місяць» = місяць учорашнього дня до вчора (1-го числа це вже минулий місяць).
    month_start = (today - datetime.timedelta(days=1)).replace(day=1)
    pm_start = (month_start - datetime.timedelta(days=1)).replace(day=1)   # попередній місяць
    booked = b7 = b3 = b1 = leads = 0
    bY = bM = bPM = 0                   # bookings among leads created yesterday / this / prev month
    old_keys = []                       # keys of booked leads created BEFORE today
    booked_keys = []                    # ключі ВСІХ поточних записів (для реєстру «коли з'явився запис»)
    # lead quality per period: leads / нецільові / без реакції (ліквід = leads-bad-noresp)
    Q = {p: {"leads": 0, "bad": 0, "noresp": 0} for p in ("yest", "d3", "d7", "month", "pmonth", "all")}
    leadsQ = []   # усі мої ліди з телефоном: дата + прапорці (для таблиць ад-сетів/креативів по періодах)
    # АУДИТ підрахунку записів (порівняння з фактами адміністратора):
    #   pm_bd/m_bd  = записи по ДАТІ ЗАПИСУ (дата_и_время_записи) у попер./поточ. місяці
    #   bd_none     = записи, де дату запису не вдалось розпарсити
    #   miss        = НЕ пораховані рядки, але зі словом «запис» у статусах (варіанти
    #                 типу «записалась», яких «запись»-матчер не ловить) + приклади
    #   pm_others   = записи серед ЧУЖИХ лідів (інший таргетолог) з датою ліда в попер.
    #                 місяці — перевірка гіпотези «адміністратор рахує всіх, дашборд — Ірину»
    #   empty_targ      = рядки з ПОРОЖНЬОЮ колонкою «таргетолог» (їх рахуємо як Ірини —
    #                     див. _iryna_row); empty_targ_bk — скільки з них із записом.
    #                     Якщо адмін каже менше записів, ніж дашборд, дивись сюди:
    #                     ймовірно, це чужі ліди без підпису таргетолога.
    audit = {"pm_bd": 0, "m_bd": 0, "bd_none": 0, "miss": 0, "samples": [],
             "pm_others": 0, "others_bk": 0, "empty_targ": 0, "empty_targ_bk": 0,
             "empty_targ_bk_today": 0}

    for k, r in seen.items():
        if not row_ok(r):
            if is_booked(r):
                audit["others_bk"] += 1
                try:
                    cd0 = datetime.date.fromisoformat(str(r.get("created_time") or "")[:10])
                    if pm_start <= cd0 < month_start: audit["pm_others"] += 1
                except Exception:
                    pass
            continue
        # рядок без підпису таргетолога — рахується як наш; фіксуємо для звірки з адміном
        if not str(r.get("таргетолог") or "").strip():
            audit["empty_targ"] += 1
            if is_booked(r):
                audit["empty_targ_bk"] += 1
                if str(r.get("created_time") or "")[:10] == today.isoformat():
                    audit["empty_targ_bk_today"] += 1
        leads += 1
        ct = str(r.get("created_time") or "")[:10]
        try:
            cd = datetime.date.fromisoformat(ct)
        except Exception:
            cd = None

        bk = is_booked(r)
        bd = (not bk) and is_bad(r)
        nr = (not bk) and (not bd) and is_noresp(r)

        # -- аудит: записи по даті ЗАПИСУ + пропущені варіанти позначок --
        if bk:
            _bdt = _book_date(r)
            if _bdt is None:
                audit["bd_none"] += 1
            else:
                if pm_start <= _bdt < month_start: audit["pm_bd"] += 1
                if _bdt >= month_start:            audit["m_bd"] += 1
        else:
            _st = _statuses(r)
            if "запис" in _st:
                audit["miss"] += 1
                if len(audit["samples"]) < 12:
                    _v = next((str(r.get(sf)) for sf in STATUS_FIELDS
                               if "запис" in str(r.get(sf) or "").lower()), "")
                    if _v and _v not in audit["samples"]:
                        audit["samples"].append(_v[:60])

        buckets = ["all"]
        if cd:
            if cd == yest: buckets.append("yest")
            if 1 <= (today - cd).days <= 3: buckets.append("d3")
            if 1 <= (today - cd).days <= 7: buckets.append("d7")
            if month_start <= cd <= yest: buckets.append("month")
            if pm_start <= cd < month_start: buckets.append("pmonth")
        for p in buckets:
            Q[p]["leads"] += 1
            if bd: Q[p]["bad"] += 1
            if nr: Q[p]["noresp"] += 1

        ph = phone9(phone_of(r))
        if ph:
            leadsQ.append({"ph": ph, "cd": cd.isoformat() if cd else "",
                           "bk": bk, "bad": bd, "nr": nr})

        if bk:
            booked += 1
            booked_keys.append("%s|%s" % (k[0], k[1]))
            if cd:
                if 1 <= (today - cd).days <= 7:
                    b7 += 1
                if 1 <= (today - cd).days <= 3:
                    b3 += 1
                if cd == yest: bY += 1
                if month_start <= cd <= yest: bM += 1
                if pm_start <= cd < month_start: bPM += 1
                if cd == today:
                    b1 += 1
                elif cd < today:
                    old_keys.append("%s|%s" % (k[0], k[1]))
            else:
                old_keys.append("%s|%s" % (k[0], k[1]))   # unknown date -> treat as old

    return {"bookings": booked, "bookings7d": b7, "bookings3d": b3, "bookings1d": b1, "bkAudit": audit,
            "bookingsYest": bY, "bookingsMonth": bM, "bookingsPrevMonth": bPM,
            "leads_seen": leads, "old_keys": old_keys, "q": Q,
            "leadsQ": leadsQ, "booked_keys": booked_keys}

def _print_mgr(mgr, v):
    qa = v["q"]["all"]; ql = qa["leads"] or 1
    liq = qa["leads"] - qa["bad"] - qa["noresp"]
    print("  sheet %-6s iryna %-4d | booked %-3d 7d %-3d yest %-2d | нецільові %d (%.0f%%)  без реакції %d (%.0f%%)  ліквід %d (%.0f%%)"
          % (mgr, v["leads_seen"], v["bookings"], v["bookings7d"], v["bookingsYest"],
             qa["bad"],    100.0 * qa["bad"]    / ql,
             qa["noresp"], 100.0 * qa["noresp"] / ql,
             liq,          100.0 * liq          / ql))

def compute_bookings(barca_camps=frozenset()):
    """Return {manager: {bookings,bookings7d,bookings1d,leads_seen}} or None on total failure."""
    today = datetime.date.fromisoformat(TODAY)
    res = {}
    taken = {MANAGER_TAKEOVER[m][0]: m for m in MANAGER_TAKEOVER}
    split = {}                                # новий менеджер -> рядки з вкладки попередника
    own = {}                                  # наступник -> рядки власної вкладки
    for mgr, gid in MANAGER_GID.items():
        try:
            rows = fetch_sheet_rows(**_sheet_args(gid))
        except Exception as e:
            print("  sheet FAIL", mgr, gid, "->", e); continue
        # додаткові CRM-вкладки (нові РК, нова таблиця): доливаємо рядки; збій
        # дод. вкладки не валить основну (дедуп у _tally_manager по телефону+часу)
        rows = list(rows)
        for extra in MANAGER_EXTRA_SHEETS.get(mgr, ()):
            try:
                if isinstance(extra, (tuple, list)):
                    ss2, ref = extra
                    kw = {"ss": ss2, "gid": ref} if str(ref).isdigit() else {"ss": ss2, "sheet": ref}
                    add = fetch_sheet_rows(**kw)
                else:
                    add = fetch_sheet_rows(sheet=extra)
                rows += [_remap_new_row(dict(r)) for r in add]
                print("  дод. CRM-вкладка %s (%s): %d рядків" % (extra, mgr, len(add)))
            except Exception as e:
                print("  дод. CRM-вкладка %s FAIL ->" % (extra,), str(e)[:80])
        if mgr in MANAGER_TAKEOVER:           # рахуємо після циклу разом з рядками попередника
            own[mgr] = rows
            continue
        # той самий лід живе в СТАРІЙ і НОВІЙ таблицях; дедуп лишає ОСТАННІЙ рядок.
        # Щоб запис, проставлений у будь-якій з копій, не загубився — рядки з
        # позначкою запису докидаємо в кінець: при дублі виграє забукований.
        if mgr in taken:                      # РК перейшла: свіжі ліди — наступнику
            nm = taken[mgr]; since = MANAGER_TAKEOVER[nm][1]
            split[nm] = [r for r in rows if str(r.get("created_time") or "")[:10] >= since]
            rows = [r for r in rows if not str(r.get("created_time") or "")[:10] >= since]
        rows += [r for r in rows if is_booked(r)]
        res[mgr] = _tally_manager(rows, today,
                                  lambda r: r.get("phone_number"), _iryna_row)
        _print_mgr(mgr, res[mgr])
    for nm, (_prev, since) in MANAGER_TAKEOVER.items():
        rows = split.get(nm, []) + [r for r in own.get(nm, [])
                                    if str(r.get("created_time") or "")[:10] >= since]
        rows += [r for r in rows if is_booked(r)]
        res[nm] = _tally_manager(rows, today, lambda r: r.get("phone_number"), _iryna_row)
        _print_mgr(nm, res[nm])

    # Барселона: ліди і записи Юліани = вкладка «Юлиана Ирина» (правило Ірини:
    # «де у моїй вкладці написано запис — то мій запис»). Без фільтрів по кампаніях.
    try:
        rows = fetch_sheet_rows(ss=BARCA_SS, sheet=BARCA_IRYNA_SHEET)
        res[BARCA_MGR] = _tally_manager(
            rows, today, _barca_phone,
            lambda r: bool(phone9(_barca_phone(r))))
        _print_mgr(BARCA_MGR, res[BARCA_MGR])
    except Exception as e:
        print("  барселона FAIL ->", e)
    return res or None

# ---------------- META: метрики по періодах + свіжі креативи ----------------
# Сирі вкладки (лід -> ad_id / adset_id по телефону). Читаються через міст, не через Windsor.
RAW_GID = {
    "Диана": "1148517845",   # 21.06.26_Praha_leads_Diana_model
    "Саида": "1993887386",   # fb.
    "Алиса": "448806878",    # fb2
    "Таня":  "651975206",    # fb3
    "Даша":  "871924069",    # fb4
    "Мага":  "978277453",    # fb5
    "Вика":  (VIKA_SS, None),   # вкладка «Fb» в окремій таблиці (за назвою, не за gid)
}
# у частини рядків Meta не віддала назву оголошення через права доступу
BROKEN_AD = "не хватает разрешений"
RAW_STATS = {}   # {вкладка: {"rows": N, "last_lead": "YYYY-MM-DD"}} — чи жива сира вкладка
# Усі ліди сирих вкладок із менеджером (і без ad/adset ID) — для capi_push.py:
# Conversions API для CRM шле в Meta етапи ліда по його Lead ID (колонка `id`).
RAW_LEADS = []   # [{"id", "created", "phone", "m", "adset_id", "tab"}]
# (телефон, менеджер) -> найсвіжіший лід цього телефону В КАМПАНІЯХ ЦЬОГО менеджера.
# 10.11.2026 (Ірина): запис належить тій менеджерці, у чиїй CRM-вкладці він стоїть.
# Daniela L. 08.11 лишила заявки Діані (15:26) і Даші (15:36); записала Діана, а raw_map
# по телефону віддавав найсвіжіший лід — ад-сет Даші 7.11 отримав чужий запис.
RAW_MAP_M = {}
# Нові сирі вкладки (після зміни лід-форм експорт пише в НОВІ вкладки — 06.08 знайдено
# fb6..fb9, "fb1,"). Менеджер визначається ПО РЯДКУ через classify(campaign_name),
# тож майбутні нові вкладки досить дописати сюди за назвою.
RAW_EXTRA = ["fb6", "fb7", "fb8", "fb9", "fb1,",
             # 20.08: знайдено ще чотири живі вкладки, яких не було в списку — через це
             # у Алисы (fbb/afb) і Диани (dfb) записи не сідали на ад-сети тижнями.
             "fbb", "afb", "dfb", "fbV", "fb4",
             # кандидати «на виріст»: при зміні форми експорт створює наступну вкладку.
             # Неіснуючі просто не прочитаються (м'яка помилка) — див. _diag.rawTabs.
             "fb10", "fb11", "fb12", "fb13", "fb14", "fb15", "fb2,", "fb3,"]
# Вгадувати назви більше не треба: беремо список вкладок із самої таблиці. Пропускаємо
# копії/бекапи — вони містять СТАРІ рядки з тими самими телефонами і перетерли б свіжу
# прив'язку до ад-сета.
RAW_SKIP_WORDS = ("copy", "recover", "backup", "бекап", "копия", "копія")
# Автоберемо лише вкладки-ЕКСПОРТИ лід-форм: назва містить «fb» (fb2, fbb, afb, dfb,
# fbV…) або починається з дати форми («28.04.26_leads_…»). CRM-вкладки менеджерів
# («Саида Влад», «Прага Диана») читаються за gid і другий раз не потрібні.
# 09.11.2026: день/місяць можуть бути з ОДНІЄЇ цифри — Meta називає вкладку за формою
# («6.11.26_Tanya_Paris (3)», «6.11.26_Tanya_Paris_НВ»); з \d\d такі вкладки не читались,
# і записи Тані з 06.11 не сідали на ад-сети й креативи.
# 04.12.2026: адмін підключила експорт нових форм Тані у вкладки «1» (3.12.26_Tanya_Paris_Noel)
# і «2» (3.12.26_Tanya_Paris_new) — назви з самих цифр теж читаємо (рядки без кампанії/ID
# _ingest і так відкидає, тож зайва вкладка нічого не зіпсує).
RAW_TAB_RE = re.compile(r"(fb|^\d{1,2}[.\-_ ]\d{1,2}[.\-_ ]\d\d|^\d{1,3}$)", re.I)
SHEET_TABS = []   # діагностика: всі НЕприховані вкладки таблиці (_diag.sheetTabs)

def list_tabs(ss=None):
    """Назви всіх вкладок таблиці (сторінка htmlview, читається без токена).
    Будь-який збій -> [] і працюємо далі за статичним RAW_EXTRA."""
    ss = ss or SHEET_ID
    try:
        req = urllib.request.Request("https://docs.google.com/spreadsheets/d/%s/htmlview" % ss,
                                     headers={"User-Agent": "Mozilla/5.0"})
        page = urllib.request.urlopen(req, timeout=60).read().decode("utf-8", "ignore")
    except Exception as e:
        print("  список вкладок НЕ отримано ->", str(e)[:80]); return []
    # htmlview будує меню з items.push({name: "...", ..., gid: "..."}) — беремо звідти.
    # ВАЖЛИВО: приховані вкладки (fb6, fb2, fb3…) сюди не потрапляють, тому це
    # ДОПОВНЕННЯ до RAW_EXTRA, а не заміна.
    names = re.findall(r'\{name:\s*"([^"]{1,80})"[^}]*gid:\s*"\d+"', page)
    return [html.unescape(n).strip() for n in names if n.strip()]

def period_metrics(periods):
    """periods = {key:(dfrom,dto)} -> {manager:{key:{ctr,cpm,freq,...}}}
    Запит БЕЗ розбивки по днях — інакше frequency порахується неправильно."""
    out = {}
    for key, (dfrom, dto) in periods.items():
        try:
            rows = meta_rows(["account_id", "campaign", "spend", "impressions", "clicks", "reach"],
                             dfrom, dto)
        except Exception as e:
            print("  meta period FAIL", key, "->", e); continue
        agg = {}
        for r in rows:
            if not acct_ok(r): continue
            kind, m = classify(r.get("campaign"))
            if m is None: continue          # inst-картки теж отримують CTR/CPM/частоту
            a = agg.setdefault(m, {"imp": 0.0, "clicks": 0.0, "spend": 0.0, "reach": 0.0})
            a["imp"]    += num(r.get("impressions")); a["clicks"] += num(r.get("clicks"))
            a["spend"]  += num(r.get("spend"));       a["reach"]  += num(r.get("reach"))
        for m, a in agg.items():
            out.setdefault(m, {})[key] = rate_metrics(a["imp"], a["clicks"], a["spend"], a["reach"])
    return out

def fetch_raw_map(barca_camps=frozenset(), prev_tabs=()):
    """phone9 -> {m, ad_id, adset_id, ad, adset} із сирих вкладок.

    ВАЖЛИВО: зв'язуємо по ID, а не по НАЗВІ. У сирій вкладці лежить назва ад-сета
    на момент захоплення ліда; Ірина ад-сети перейменовує, тому join по назві
    втрачає ліди (перевірено: tochka15 — 62 ліди в Meta, 18 при join по назві)."""
    raw_map, got = {}, {}
    RAW_STATS.clear()   # діагностика: чи вкладка ЖИВА (наповнюється новими лідами)
    RAW_LEADS.clear()
    RAW_MAP_M.clear()

    def _ingest(rows_all, default_mgr, tabname):
        """Рядки однієї вкладки -> raw_map. Менеджер рядка = classify(campaign_name)
        (форми міняються, і той самий tab може містити кампанії різних менеджерів);
        fallback — default_mgr вкладки (для рядків без розпізнаної кампанії)."""
        n = 0
        _lastc = max((str(r.get("created_time") or "")[:10] for r in rows_all), default="")
        RAW_STATS[tabname] = {"rows": len(rows_all), "last_lead": _lastc}
        for r in rows_all:
            # російськомовні форми (Мінськ 21.11_…_RU -> mFb) пишуть телефон у «номер_телефона»
            ph     = phone9(r.get("phone_number") or r.get("номер_телефона"))
            ad_id  = _strip_id_prefix(r.get("ad_id"))
            as_id  = _strip_id_prefix(r.get("adset_id"))
            if BROKEN_AD in ad_id: ad_id = ""    # Meta не віддала ad_id через права
            if BROKEN_AD in as_id: as_id = ""
            _k, _m = classify(r.get("campaign_name"))
            mgr = camp_mgr(r.get("campaign_name"), r.get("created_time"), _m or default_mgr)
            if not mgr:
                continue
            if not camp_active_on(r.get("campaign_name"), r.get("created_time")):
                continue        # лід до передачі РК — належить попередньому менеджеру
            RAW_LEADS.append({"id": r.get("id"), "created": r.get("created_time"), "phone": ph,
                              "m": mgr, "adset_id": as_id, "tab": tabname})
            # для АД-СЕТ-атрибуції досить adset_id — не викидаємо рядок лише через брак ad_id
            if not ph or (not ad_id and not as_id):
                continue
            # той самий телефон у кількох формах -> прив'язка до НАЙСВІЖІШОГО ліда,
            # а не до вкладки, прочитаної останньою (приховані вкладки читаються в кінці)
            ct = str(r.get("created_time") or "")
            if ct and ct < (raw_map.get(ph) or {}).get("ct", ""):
                continue
            hit = {"m": mgr, "ad_id": ad_id, "adset_id": as_id,
                   "ad":    str(r.get("ad_name") or ""),
                   "adset": str(r.get("adset_name") or ""), "ct": ct}
            if not (ct and ct < (RAW_MAP_M.get((ph, mgr)) or {}).get("ct", "")):
                RAW_MAP_M[(ph, mgr)] = hit
            raw_map[ph] = hit
            got[mgr] = got.get(mgr, 0) + 1
            n += 1
        print("  сира вкладка %-8s -> %d лідів з ID (останній %s)" % (tabname, n, _lastc or "?"))

    for mgr, gid in RAW_GID.items():
        try:
            args = {"ss": gid[0], "sheet": "Fb"} if isinstance(gid, (tuple, list)) else {"gid": gid}
            _ingest(fetch_sheet_rows(**args), mgr, mgr)
        except Exception as e:
            print("  сира вкладка НЕ прочиталась:", mgr, "->", str(e)[:90])
    # нові вкладки (експорт після зміни форм) — менеджер лише з campaign_name.
    # Список доповнюємо реальними вкладками таблиці, щоб чергова нова вкладка
    # підхопилась сама, а не через місяць, коли CPA поїде.
    extra = list(RAW_EXTRA)
    SHEET_TABS[:] = list_tabs()
    for t in SHEET_TABS:
        if t in extra or any(w in t.lower() for w in RAW_SKIP_WORDS):
            continue
        if RAW_TAB_RE.search(t):
            extra.append(t)
    for name in extra:
        try:
            _ingest(fetch_sheet_rows(sheet=name), None, name)
        except Exception as e:
            print("  дод. вкладка", name, "->", str(e)[:60])
    # НОВА таблиця (з 05.09): її сирі fb-вкладки (fbS, fbMI, fbTI…) читаємо так само;
    # вони йдуть ПІСЛЯ старих, тож для того самого телефону виграє свіжіша прив'язка
    new_seen = set()
    try:
        for t in list_tabs(NEW_SS):
            if any(w in t.lower() for w in RAW_SKIP_WORDS):
                continue
            if RAW_TAB_RE.search(t):
                try:
                    _ingest(fetch_sheet_rows(ss=NEW_SS, sheet=t), None, "new:" + t)
                    new_seen.add(t)
                except Exception as e:
                    print("  нова сира вкладка", t, "->", str(e)[:60])
    except Exception as e:
        print("  нова таблиця: список вкладок FAIL ->", str(e)[:80])
    # 23.10.2026: адмін СХОВАЛА сирі вкладки й тут (fb5/fbTI — форма 02.08.26_Tanya_newParis,
    # fb3 — Алиса, fb1/fbMI — Мага) -> htmlview їх не віддає, записи Тані перестали сідати
    # на ад-сети (алерти «0 записів у CRM»). Читаємо за назвою; якщо на невідому назву
    # прийде ПЕРША вкладка таблиці (так робить gviz) — такий «двійник» відкидаємо.
    try:
        _fallback = [r.get("id") for r in fetch_sheet_rows(ss=NEW_SS, sheet="__no_such_tab__")[:5]]
    except Exception:
        _fallback = None
    for _t in NEW_HIDDEN_RAW:
        if _t in new_seen:
            continue
        try:
            _rows = fetch_sheet_rows(ss=NEW_SS, sheet=_t)
            if _fallback is not None and [r.get("id") for r in _rows[:5]] == _fallback:
                continue                      # такої вкладки нема — gviz підсунув першу
            _ingest(_rows, None, "new:" + _t)
        except Exception as e:
            print("  нова прихована вкладка", _t, "->", str(e)[:60])
    # 03.12.2026: адмін ховає вкладки знову й знову. Вкладку, яку пайплайн хоч раз бачив
    # (ключ «new:…» у _diag.rawTabs попереднього data.json), читаємо за назвою й далі,
    # навіть якщо її сховали, — інакше записи менеджера тихо злітають з ад-сетів.
    for _k in prev_tabs:
        if not str(_k).startswith("new:"):
            continue
        _t = str(_k)[4:]
        if _t in new_seen or _t in NEW_HIDDEN_RAW:
            continue
        try:
            _rows = fetch_sheet_rows(ss=NEW_SS, sheet=_t)
            if _fallback is not None and [r.get("id") for r in _rows[:5]] == _fallback:
                continue
            _ingest(_rows, None, "new:" + _t)
            print("  прихована (запам'ятована) вкладка new:%s -> %d рядків" % (_t, len(_rows)))
        except Exception as e:
            print("  запам'ятована вкладка", _t, "->", str(e)[:60])
    # Даник (стара форма, 12–23.09) і Сюзанна (нова форма, з 24.09) — одна РК, різні вкладки
    for _gid, _tab, _mgr in (("130416952", "danik:fbD", "Даник"), ("1482232096", "danik:fb3", "Сюзанна")):
        try:
            _ingest(fetch_sheet_rows(ss=DANIK_SS, gid=_gid), _mgr, _tab)
        except Exception as e:
            print("  сира вкладка", _tab, "->", str(e)[:60])
    # Каріна: сира вкладка fb1 у тій самій таблиці (fbK — РК Вери, не читаємо)
    try:
        _ingest(fetch_sheet_rows(ss=DANIK_SS, gid="501615709"), "Карина", "danik:fb1")
    except Exception as e:
        print("  сира вкладка fb1 (Каріна) ->", str(e)[:60])
    # Катя (з 28.10): нова форма «18.09.26_newParis_Катя» -> сира вкладка fb4 тієї ж таблиці
    try:
        _ingest(fetch_sheet_rows(ss=DANIK_SS, gid="1312306712"), "Катя", "danik:fb4")
    except Exception as e:
        print("  сира вкладка fb4 (Катя) ->", str(e)[:60])
    # Новий кабінет (НВ): fb-вкладки таблиці «Лиды НВ» (fb1 = Saida Paris, fb2 = Minsk)
    nb_seen = set()
    try:
        for t in list_tabs(NB_SS):
            if any(w in t.lower() for w in RAW_SKIP_WORDS):
                continue
            if RAW_TAB_RE.search(t):
                try:
                    _ingest(fetch_sheet_rows(ss=NB_SS, sheet=t), None, "nb:" + t)
                    nb_seen.add(t)
                except Exception as e:
                    print("  НВ сира вкладка", t, "->", str(e)[:60])
    except Exception as e:
        print("  таблиця НВ: список вкладок FAIL ->", str(e)[:80])
    # 21.10.2026 адмін СХОВАЛА старі fb1/fb2 — список вкладок їх більше не віддає, і записи
    # Саиди НВ / Мінська (вересень) перестали сідати на ад-сети. Читаємо їх напряму за gid.
    for _gid, _t in (("690349092", "fb1"), ("861659997", "fb2")):
        if _t in nb_seen:
            continue
        try:
            _ingest(fetch_sheet_rows(ss=NB_SS, gid=_gid), None, "nb:" + _t)
        except Exception as e:
            print("  НВ прихована вкладка", _t, "->", str(e)[:60])
    # 23.10.2026 схована й fb3 (форма 14.10.26_Tanya_newParis_НВ) — gid невідомий, читаємо за назвою
    try:
        _nb_fb = [r.get("id") for r in fetch_sheet_rows(ss=NB_SS, sheet="__no_such_tab__")[:5]]
    except Exception:
        _nb_fb = None
    # fb6 — перший експорт форми 6.11.26_Tanya_Paris_НВ, схована 07.11;
    # fb4 — стара форма Мінська 16.10_Minsk_SMAS_zona_Telegram1, схована ~25.11 (ліди йшли ще до 30.11)
    # 6.11.26_Tanya_Paris_НВ — живий експорт тієї ж форми, схований 03.12 (дублює fb6)
    _nb_hidden = ("fb3", "fb4", "fb6", "6.11.26_Tanya_Paris_НВ")
    for _t in _nb_hidden:
        if _t in nb_seen:
            continue
        try:
            _rows = fetch_sheet_rows(ss=NB_SS, sheet=_t)
            if _nb_fb is not None and [r.get("id") for r in _rows[:5]] == _nb_fb:
                continue
            _ingest(_rows, None, "nb:" + _t)
        except Exception as e:
            print("  НВ прихована вкладка", _t, "->", str(e)[:60])
    # як і в новій таблиці: раз бачена вкладка НВ читається за назвою й після приховування
    for _k in prev_tabs:
        if not str(_k).startswith("nb:"):
            continue
        _t = str(_k)[3:]
        if _t in nb_seen or _t in _nb_hidden or _t in ("fb1", "fb2"):
            continue
        try:
            _rows = fetch_sheet_rows(ss=NB_SS, sheet=_t)
            if _nb_fb is not None and [r.get("id") for r in _rows[:5]] == _nb_fb:
                continue
            _ingest(_rows, None, "nb:" + _t)
            print("  прихована (запам'ятована) вкладка nb:%s -> %d рядків" % (_t, len(_rows)))
        except Exception as e:
            print("  запам'ятована вкладка НВ", _t, "->", str(e)[:60])
    raw_ok = [m for m, c in got.items() if c > 0]
    # Барселона (окрема таблиця, прив'язка тільки по кампаніях Ірини)
    try:
        n = 0
        for ph, hit in fetch_barcelona_raw(barca_camps).items():
            if hit["ad_id"] or hit["adset_id"]:     # для ад-сета досить adset_id
                raw_map[ph] = hit; n += 1
        if n:
            raw_ok.append(BARCA_MGR)
        print("  сира вкладка %-6s -> %d лідів з ID" % (BARCA_MGR, n))
    except Exception as e:
        print("  сира вкладка НЕ прочиталась:", BARCA_MGR, "->", str(e)[:90])
    print("  сирі вкладки працюють для:", ", ".join(raw_ok) if raw_ok else "нікого")
    return raw_map, raw_ok

def _in_period(cd, dfrom, dto):
    """cd/dfrom/dto — ISO-рядки дат; для ISO порівняння рядків == порівнянню дат."""
    return bool(cd) and dfrom <= cd <= dto

def _active_ids(id_field, yest_s):
    """ID (ад-сетів чи оголошень) з витратами > 0 вчора/сьогодні — «активні».
    Один і той самий набір для всіх періодів, щоб таблиці не розросталися
    від давно вимкнених."""
    recent = meta_rows(["account_id", id_field, "spend"], yest_s, TODAY)
    return {str(r.get(id_field) or "") for r in recent
            if acct_ok(r) and num(r.get("spend")) > 0}

def build_adsets(periods, yest_s, bk, raw_map, raw_ok):
    """Ад-сети ПО КОЖНОМУ ПЕРІОДУ: метрики Meta + ЯКІСТЬ лідів (нецільові / без
    реакції / записи). Повертає {period_key: [рядки]}. Період, який не вдалось
    отримати, просто відсутній у результаті — main() лишить для нього старі дані.
    Саме тут видно проблеми таргетингу (гео, радіус), яких не видно на рівні креативу."""
    # liveA = ад-сети, що ЗАРАЗ реально крутяться (effective_status ACTIVE). Вимкнені
    # НЕ ховаємо — показуємо сірим (act=False), як креативи, щоб бачити виключене.
    # bmap = денний бюджет ад-сета зараз ($); якщо бюджет на рівні РК (CBO) — бюджет РК, lvl="campaign"
    liveA, bmap = None, {}
    if META_TOKEN:
        liveA = set()
        for x in _graph_all("adsets", "id,effective_status,daily_budget,campaign{daily_budget}"):
            aid = str(x.get("id"))
            if x.get("effective_status") == "ACTIVE":
                liveA.add(aid)
            b, lvl = num(x.get("daily_budget")), "adset"
            if not b:
                b, lvl = num((x.get("campaign") or {}).get("daily_budget")), "campaign"
            if b:
                bmap[aid] = (round(b / 100.0, 2), lvl)
    out = {}
    for key, (dfrom, dto) in periods.items():
        try:
            rows = meta_rows(["account_id", "campaign", "adset_id", "adset_name", "spend",
                              "impressions", "clicks", "reach", "actions_lead"], dfrom, dto)
        except Exception as e:
            print("  ад-сети period FAIL", key, "->", e); continue
        agg = {}
        for r in rows:
            if not acct_ok(r): continue
            kind, m = classify(r.get("campaign"))
            if m is None: continue          # inst-ад-сети показуємо (витрати/CTR з Meta)
            aid = str(r.get("adset_id") or "")
            if not aid: continue
            a = agg.setdefault(aid, {"m": m, "campaign": r.get("campaign"),
                                     "adset": r.get("adset_name"),
                                     "spend": 0.0, "leads": 0,
                                     "imp": 0.0, "clicks": 0.0, "reach": 0.0})
            if r.get("adset_name"): a["adset"] = r.get("adset_name")   # завжди свіжа назва
            a["spend"] += num(r.get("spend")); a["leads"] += int(num(r.get("actions_lead")))
            a["imp"]   += num(r.get("impressions")); a["clicks"] += num(r.get("clicks"))
            a["reach"] += num(r.get("reach"))

        # якість лідів по ад-сетах: ліди періоду -> ад-сет ПО adset_id (не по назві!)
        qmap = {}   # adset_id -> {leads,bad,noresp,book}
        for mgr in (raw_ok if bk else []):
            for L in (bk.get(mgr, {}) or {}).get("leadsQ", []):
                if not _in_period(L["cd"], dfrom, dto):
                    continue
                # спершу лід цього телефону в кампаніях ТІЄЇ Ж менеджерки (чия CRM-вкладка),
                # і лише якщо такого нема — будь-який (у Парижі сирі вкладки перехресні, тому
                # вимагати hit["m"]==mgr не можна: раніше це губило 11/13 записів Саиди)
                hit = RAW_MAP_M.get((L["ph"], mgr)) or raw_map.get(L["ph"])
                if not hit or not hit["adset_id"]:
                    continue
                q = qmap.setdefault(hit["adset_id"], {"leads": 0, "bad": 0, "noresp": 0, "book": 0})
                q["leads"] += 1
                if L["bad"]: q["bad"] += 1
                if L["nr"]:  q["noresp"] += 1
                if L["bk"]:  q["book"] += 1

        res = []
        for aid, a in agg.items():
            m = a["m"]; sp = round(a["spend"], 2); ld = a["leads"]
            rm = rate_metrics(a["imp"], a["clicks"], a["spend"], a["reach"])
            q = qmap.get(aid) if m in raw_ok else None
            book = q["book"] if q else None
            bud, blvl = bmap.get(aid, (None, None))
            res.append({"m": m, "id": aid, "campaign": a["campaign"], "adset": a["adset"],
                        "act": (aid in liveA) if liveA is not None else True,
                        "budget": bud, "blvl": blvl,
                        "spend": sp, "leads": ld,
                        "cpl": round(sp / ld, 2) if ld else None,
                        "ctr": rm["ctr"], "freq": rm["freq"], "cpm": rm["cpm"],
                        "book": book,
                        "cpa": round(sp / book, 2) if book else None,
                        "q": q})
        res.sort(key=lambda x: (x.get("act") is False, -(x["spend"] or 0)))
        out[key] = res
        print("  ад-сети [%-5s]: %d рядків (%d активних), якість є для %d"
              % (key, len(res), sum(1 for x in res if x.get("act") is not False),
                 sum(1 for x in res if x["q"])))
    return out

def build_creatives(periods, yest_s, bk, raw_map, raw_ok):
    """Креативи ПО КОЖНОМУ ПЕРІОДУ. Показуємо ВСІ, що мали витрати в періоді;
    прапорець "act" = чи крутиться зараз (effective_status ACTIVE з кабінету) — сайт
    показує неактивні сірим. Повертає {period_key: [рядки]}."""
    active = _active_ids("ad_id", yest_s); live = ({str(x.get("id")) for x in _graph_all("ads", "id,effective_status") if x.get("effective_status") == "ACTIVE"} if META_TOKEN else None)
    out = {}
    for key, (dfrom, dto) in periods.items():
        try:
            ads = meta_rows(["account_id", "campaign", "adset_name", "ad_id", "ad_name", "spend",
                             "impressions", "clicks", "reach", "actions_lead"], dfrom, dto)
        except Exception as e:
            print("  creatives period FAIL", key, "->", e); continue
        agg = {}
        for r in ads:
            if not acct_ok(r): continue
            kind, m = classify(r.get("campaign"))
            if m is None: continue          # inst-креативи показуємо (витрати/CTR з Meta)
            aid = str(r.get("ad_id") or "")
            if not aid: continue
            a = agg.setdefault(aid, {"m": m, "campaign": r.get("campaign"),
                                     "adset": r.get("adset_name"), "ad": r.get("ad_name"),
                                     "spend": 0.0, "leads": 0,
                                     "imp": 0.0, "clicks": 0.0, "reach": 0.0})
            if r.get("ad_name"):    a["ad"]    = r.get("ad_name")      # завжди свіжі назви
            if r.get("adset_name"): a["adset"] = r.get("adset_name")
            a["spend"] += num(r.get("spend")); a["leads"] += int(num(r.get("actions_lead")))
            a["imp"]   += num(r.get("impressions")); a["clicks"] += num(r.get("clicks"))
            a["reach"] += num(r.get("reach"))

        # записи періоду -> креатив ПО ad_id (не по назві!)
        bmap = {}   # ad_id -> book count
        for mgr in (raw_ok if bk else []):
            for L in (bk.get(mgr, {}) or {}).get("leadsQ", []):
                if not L["bk"] or not _in_period(L["cd"], dfrom, dto):
                    continue
                hit = RAW_MAP_M.get((L["ph"], mgr)) or raw_map.get(L["ph"])   # див. build_adsets
                if hit and hit["ad_id"]:
                    bmap[hit["ad_id"]] = bmap.get(hit["ad_id"], 0) + 1

        res = []
        for aid, a in agg.items():
            m = a["m"]; sp = round(a["spend"], 2); ld = a["leads"]
            rm = rate_metrics(a["imp"], a["clicks"], a["spend"], a["reach"])
            book = bmap.get(aid, 0) if (m in raw_ok and bk and m in bk) else None
            res.append({"m": m, "name": a["ad"], "adset": a["adset"], "campaign": a["campaign"],
                        "act": (aid in live) if live is not None else (aid in active),
                        "spend": sp, "leads": ld,
                        "cpl":  round(sp / ld, 2) if ld else None,
                        "book": book,
                        "cpa":  round(sp / book, 2) if book else None,
                        "conv": round(book / ld * 100, 1) if (book is not None and ld) else None,
                        "ctr": rm["ctr"], "freq": rm["freq"], "cpm": rm["cpm"]})
        res.sort(key=lambda c: (not c["act"], c["cpa"] if c["cpa"] is not None else 1e9))
        out[key] = res
        print("  creatives [%-5s]: %d рядків (%d активних)"
              % (key, len(res), sum(1 for c in res if c["act"])))
    return out

HIST_FETCH_DAYS = 35   # скільки днів тягнемо з Meta при кожному оновленні
HIST_KEEP_DAYS  = 70   # скільки днів історії тримаємо в data.json

def build_adset_hist(cur, bk, raw_map, raw_ok):
    """Щоденна історія по ад-сетах: {adset_id: {m, adset, campaign, days:{дата:[spend, leads, book]}}}.

    Фундамент аналітики масштабування: тренд CPL по днях, порівняння «до/після»
    зміни бюджету, вік нової РК. Свіжі HIST_FETCH_DAYS днів перезаписуються при
    кожному оновленні (записи доганяють ліди з лагом), старіші дні зберігаються
    зі старого data.json до HIST_KEEP_DAYS. Повертає None, якщо Meta нічого не
    віддала — тоді стара історія лишається як була."""
    td = datetime.date.fromisoformat(TODAY)
    hfrom = max(DATE_FROM, (td - datetime.timedelta(days=HIST_FETCH_DAYS - 1)).isoformat())
    rows = meta_rows(["date", "account_id", "campaign", "adset_id", "adset_name",
                      "spend", "actions_lead"], hfrom, TODAY)
    fresh = {}
    for r in rows:
        if not acct_ok(r):
            continue
        kind, m = classify(r.get("campaign"))
        if m is None:
            continue
        aid = str(r.get("adset_id") or ""); d = str(r.get("date") or "")[:10]
        if not aid or not d:
            continue
        m = camp_mgr(r.get("campaign"), d, m)
        h = fresh.setdefault(aid, {"m": m, "adset": r.get("adset_name"),
                                   "campaign": r.get("campaign"), "days": {}})
        if r.get("adset_name"): h["adset"] = r.get("adset_name")
        cell = h["days"].setdefault(d, [0.0, 0, 0])
        cell[0] = round(cell[0] + num(r.get("spend")), 2)
        cell[1] += int(num(r.get("actions_lead")))
    if not fresh:
        return None
    # записи по днях (за датою СТВОРЕННЯ ліда) -> ад-сет по adset_id —
    # та сама атрибуція, що в build_adsets (по ID, не по назві)
    for mgr in (raw_ok if bk else []):
        for L in (bk.get(mgr, {}) or {}).get("leadsQ", []):
            if not L["bk"] or not L["cd"] or L["cd"] < hfrom:
                continue
            aid = (RAW_MAP_M.get((L["ph"], mgr)) or raw_map.get(L["ph"]) or {}).get("adset_id")
            if aid in fresh:
                fresh[aid]["days"].setdefault(L["cd"], [0.0, 0, 0])[2] += 1
    # злиття зі старою історією: свіжі дні поверх, старіші за вікно — лишаються
    cutoff = (td - datetime.timedelta(days=HIST_KEEP_DAYS)).isoformat()
    prev = cur.get("adsHist") or {}
    for aid, ph in prev.items():
        old_days = {d: v for d, v in (ph.get("days") or {}).items()
                    if cutoff <= d and (d < hfrom or d in DAILY_MISSING)}
        if aid in fresh:
            merged = dict(old_days); merged.update(fresh[aid]["days"])
            fresh[aid]["days"] = merged
        elif old_days:
            fresh[aid] = {"m": ph.get("m"), "adset": ph.get("adset"),
                          "campaign": ph.get("campaign"), "days": old_days}
    return fresh

def _graph_all(edge, fields, extra=None):
    """GET /act_{ACCOUNT}/{edge} з пагінацією -> список рядків."""
    params = {"fields": fields, "limit": "200", "access_token": META_TOKEN}
    if extra:
        params.update(extra)
    out = []
    for acct in ACCOUNTS:
        url = "%s/act_%s/%s?%s" % (GRAPH_API, acct, edge, urllib.parse.urlencode(params))
        try:
            while url:
                try:
                    payload = http_json(url)
                except urllib.error.HTTPError as he:
                    try: body = he.read().decode("utf-8", "replace")[:300]
                    except Exception: body = ""
                    print("  graph %s HTTP %s: %s" % (edge, he.code, body))
                    raise
                out += payload.get("data", [])
                url = (payload.get("paging") or {}).get("next")
        except Exception as e:
            if acct == ACCOUNT:
                raise
            print("  graph %s (кабінет %s) FAIL -> пропускаю: %s" % (edge, acct, str(e)[:80]))
    return out

def _local_date(ts):
    """created_time ад-сетів приходить з коректним зсувом — просто переводимо в TZ."""
    s = str(ts or "")
    try:
        if len(s) >= 5 and s[-5] in "+-" and ":" not in s[-5:]:
            s = s[:-2] + ":" + s[-2:]          # '+0000' -> '+00:00' для fromisoformat
        return datetime.datetime.fromisoformat(s).astimezone(TZ).date().isoformat()
    except Exception:
        return s[:10]

_ACT_TZ = None   # часовий пояс рекламного кабінету (лениво з API)

def _account_tz():
    """Часовий пояс РЕКЛАМНОГО КАБІНЕТУ — саме в ньому Ads Manager показує журнал
    змін, тому і ми показуємо час у ньому, щоб збігалося з тим, що бачить Ірина."""
    global _ACT_TZ
    if _ACT_TZ is not None:
        return _ACT_TZ
    tzname = off = None
    try:
        url = "%s/act_%s?%s" % (GRAPH_API, ACCOUNT, urllib.parse.urlencode(
            {"fields": "timezone_name,timezone_offset_hours_utc",
             "access_token": META_TOKEN}))
        info = http_json(url)
        tzname = info.get("timezone_name")
        off = info.get("timezone_offset_hours_utc")
        print("  account tz:", tzname, "| offset:", off)
    except Exception as e:
        print("  account tz FAIL:", str(e)[:100])
    try:
        from zoneinfo import ZoneInfo
        _ACT_TZ = ZoneInfo(tzname)
    except Exception:
        _ACT_TZ = (datetime.timezone(datetime.timedelta(hours=float(off)))
                   if off is not None else TZ)
    return _ACT_TZ

def _activity_local_dt(ts):
    """event_time з /activities — справжній UTC. Кабінет показує журнал у часовому
    поясі рекламного акаунта (НЕ празькому!) — переводимо туди ж, щоб дата й час на
    дашборді збігалися з журналом Ads Manager. (Зміна Діани «17.07 01:11» у кабінеті
    прийшла як 2026-07-16T21:11+0000 — кабінет виявився Asia/Dubai, UTC+4.)
    Повертає datetime або None, якщо не розпарсилось."""
    s = str(ts or "")
    try:
        if len(s) >= 5 and s[-5] in "+-" and ":" not in s[-5:]:
            s = s[:-2] + ":" + s[-2:]
        return datetime.datetime.fromisoformat(s).astimezone(_account_tz())
    except Exception:
        return None

def _budget_amt(v):
    """Сума з extra_data: центи числом або вкладений обʼєкт. Реальний формат Meta:
    {"old_value":{"type":"payment_amount","currency":"USD","old_value":1000,...},
     "new_value":{...,"new_value":1200,...}} — сума лежить ще раз під тим самим ключем."""
    if isinstance(v, str) and v[:1] in "{[":
        try:
            v = json.loads(v)
        except Exception:
            pass
    if isinstance(v, dict):
        for k in ("daily_budget", "lifetime_budget", "budget",
                  "new_value", "old_value", "value", "amount"):
            if v.get(k) is not None:
                v = v[k]
                break
    return round(num(v) / 100.0, 2) if num(v) > 0 else None

def fetch_scaling():
    """Блок «Масштабування»: активні ад-сети з денним бюджетом (свій або CBO-кампанії)
    + остання зміна бюджету з журналу кабінету (/activities). Рекомендацію рахує сайт.
    Без META_TOKEN повертає None -> старий блок у data.json лишається як був."""
    if not META_TOKEN:
        return None
    adsets = _graph_all("adsets",
                        "id,name,daily_budget,effective_status,created_time,"
                        "campaign{id,name,daily_budget}")
    # журнал змін бюджету: остання подія (для chg) + ПОВНИЙ лог по кожному object_id
    # (для аналізу «CPL до/після зміни»; бюджети Meta віддає в центах)
    events = {}
    evlog = {}
    dbg = 0
    try:
        for ev in _graph_all("activities", "event_time,event_type,object_id,extra_data",
                             {"since": DATE_FROM, "limit": "500"}):
            et = str(ev.get("event_type") or "").lower()
            if "budget" not in et:
                continue
            if dbg < 8:   # діагностика в лог Actions: сирий формат подій
                print("  budget ev:", ev.get("event_time"), "|", et, "|",
                      str(ev.get("extra_data"))[:160])
                dbg += 1
            oid = str(ev.get("object_id") or "")
            t = str(ev.get("event_time") or "")
            if not oid:
                continue
            old = new = None
            try:
                x = ev.get("extra_data") or {}
                if isinstance(x, str):
                    x = json.loads(x or "{}")
                # нульові/порожні суми Meta пише для частини подій — показуємо тільки реальні
                old = _budget_amt(x.get("old_value"))
                new = _budget_amt(x.get("new_value"))
            except Exception:
                pass
            evlog.setdefault(oid, []).append({"t": t, "old": old, "new": new})
            if oid not in events or t > events[oid]["t"]:
                events[oid] = {"t": t, "old": old, "new": new}
    except Exception as e:
        print("  activities FAIL (історія бюджетів недоступна):", str(e)[:120])
    out = []
    for a in adsets:
        if a.get("effective_status") != "ACTIVE":
            continue
        camp = a.get("campaign") or {}
        kind, m = classify(camp.get("name"))
        if m is None:
            continue
        b = a.get("daily_budget"); lvl = "adset"; evt_id = str(a.get("id"))
        if not num(b) and num(camp.get("daily_budget")):
            b = camp.get("daily_budget"); lvl = "campaign"; evt_id = str(camp.get("id"))
        ev = events.get(evt_id)
        chg = None
        if ev:
            ldt = _activity_local_dt(ev["t"])
            chg = {"date": ldt.date().isoformat() if ldt else str(ev["t"])[:10],
                   "time": ldt.strftime("%H:%M") if ldt else None,
                   "from": ev["old"], "to": ev["new"]}
        out.append({"m": m, "id": str(a.get("id")), "adset": a.get("name"),
                    "campaign": camp.get("name"),
                    "budget": round(num(b) / 100.0, 2) if num(b) else None,
                    "lvl": lvl, "created": _local_date(a.get("created_time")),
                    "chg": chg})
    return out, evlog

def _dd(s):
    return "%s.%s" % (s[8:10], s[5:7]) if s and len(str(s)) >= 10 else str(s or "")

def _range_cpl(days, dfrom, dto):
    """days = {дата: [spend, leads, book]} -> (spend, leads, cpl) за діапазон дат."""
    sp = sum(v[0] for d, v in days.items() if dfrom <= d <= dto)
    ld = sum(v[1] for d, v in days.items() if dfrom <= d <= dto)
    return round(sp, 2), ld, (round(sp / ld, 2) if ld else None)

def _agg_days(days, lo, hi):
    s = l = b = 0.0
    for d, v in (days or {}).items():
        if lo <= d <= hi:
            s += v[0] or 0; l += v[1] or 0; b += (v[2] if len(v) > 2 else 0) or 0
    return s, l, b

def build_scale(out):
    """Чи можна масштабувати кожен активний ад-сет — ТІ САМІ правила, що scripts/scale.py
    скіла meta-ads-analysis (Ірина, 10.10; на сайт — 18.10). {adset_id: {v, to, pct, until, why}}:
      v = "up" (можна, to/pct), "wait" (until), "no" (why), "new" (тест ≤3 дн.).
    1) факт адміна менеджера за 7 дн. (заповнені дні) ≤ жовтого порогу міста; 2) запис CRM ад-сета
    за 14 зрілих днів (ліди D-15…D-2) ≤0.9× менеджера і ≥5 записів; 3) ≥3 дні після зміни бюджету;
    4) після підняття ≥4 дні і «втрималось» (ціна ліда не +20 п.п. понад сусідів, запис ≤1.3×);
    5) частота 7 дн. <1.8. Крок +20% (+30%, якщо ≥10 записів і запис ≤0.7× менеджера)."""
    LC = out.get("lifecycle") or []; H = out.get("adsHist") or {}
    M = out.get("managers") or {}; FD = out.get("factDaily") or {}
    if not LC:
        return None
    T = datetime.date.fromisoformat(TODAY)
    D = lambda k: (T + datetime.timedelta(days=k)).isoformat()
    ddm = lambda s: "%s.%s" % (s[8:10], s[5:7])
    A7 = {(r.get("m"), r.get("adset")): r for r in ((out.get("adsets") or {}).get("d7") or [])}
    lo14, hi14 = D(-15), D(-2)
    health = {}
    for m, n in M.items():
        fdm = FD.get(m) or {}
        last = max((k for k in fdm if k < TODAY), default=None)
        thr = CPA_THR.get(n.get("city"))
        if not last or not thr:
            health[m] = (None, thr); continue
        sp = sum((n["spend"][i] or 0) for i, d in enumerate(n.get("dates") or []) if D(-7) <= d <= last)
        b = sum(v or 0 for d, v in fdm.items() if D(-7) <= d <= last)
        health[m] = (sp / b if b else None, thr)
    owner = {r.get("id"): r.get("m") for r in LC}
    own = lambda aid, r: owner.get(aid, r.get("m"))
    mgr14 = {}
    for aid, r in H.items():
        x = _agg_days(r.get("days"), lo14, hi14)
        t = mgr14.setdefault(own(aid, r), [0, 0, 0])
        t[0] += x[0]; t[1] += x[1]; t[2] += x[2]
    BL = out.get("budgetLog") or {}
    res = {}
    for r in LC:
        m, aid, bud = r.get("m"), r.get("id"), r.get("budget") or 0
        if str(m).startswith("Инста") or not aid:
            continue
        chg = r.get("chg") or {}; cd = chg.get("date")
        # lifecycle бачить лише зміни з поточного вікна /activities; budgetLog накопичує всю
        # історію — беремо НАЙПІЗНІШУ зміну звідти (18.10: Алиса paris25 підняли 13.10, а chg був 20.08)
        evs = [e for e in (BL.get(aid) or []) if e.get("date")]
        if evs:
            le = max(evs, key=lambda e: (e.get("t") or e["date"]))
            if not cd or le["date"] > cd:
                chg = {"date": le["date"], "time": le.get("time"), "from": le.get("from"), "to": le.get("to")}
                cd = chg["date"]
        h = (H.get(aid) or {}).get("days") or {}
        cpa_m, thr = health.get(m, (None, None))
        s14, l14, b14 = _agg_days(h, lo14, hi14)
        mt = mgr14.get(m) or [0, 0, 0]
        mcpa = mt[0] / mt[2] if mt[2] else None
        cpa14 = s14 / b14 if b14 else None
        freq = (A7.get((m, r.get("adset"))) or {}).get("freq")
        nums = "запис CRM за 14 зрілих днів %s (%d зап.) проти %s у менеджера; факт менеджера 7 дн. %s" % (
            ("$%.2f" % cpa14) if cpa14 else "—", b14, ("$%.2f" % mcpa) if mcpa else "—",
            ("$%.2f" % cpa_m) if cpa_m else "—")
        v = None
        # подія без сум (from/to None) = СТВОРЕННЯ ад-сета, а не зміна бюджету
        created_evt = bool(cd) and chg.get("from") is None and chg.get("to") is None
        # старт = перший день із витратами (lifecycle.age рахує від created, а запуск буває пізніше)
        first = min((d for d, x in h.items() if (x[0] or 0) > 0), default=None)
        full = (T - datetime.date.fromisoformat(first)).days if first else 0
        if (r.get("age") or 99) <= 3 or (first and full < 3):
            st = first or r.get("created") or ""
            v = {"v": "new", "short": "новий", "until": D(3 - full) if first else None,
                 "why": "новий ад-сет: запущено %s, закритих днів %d — оцінка після 3 повних днів; %s" % (
                     ddm(st) if st else "?", full, nums)}
        elif cpa_m is None or thr is None:
            v = {"v": "no", "short": "нема факту", "why": "немає факту адміна або порогу міста"}
        elif cpa_m > thr[0]:
            v = {"v": "no", "short": "менеджер дорогий", "why": "менеджер дорогий: факт 7 дн. $%.2f > $%d — спершу здешевити" % (cpa_m, thr[0])}
        elif b14 < 5 and cpa14 is not None and mcpa and cpa14 <= 0.9 * mcpa:
            # ціна запису вже добра, але записів на дозрілих днях ще <5 — не «ні», а «чекати»
            v = {"v": "wait", "short": "добрий, %d/5 записів" % b14,
                 "why": "запис %s — кращий за менеджера, але на дозрілих днях лише %d записи (для рішення треба ≥5, щоб не масштабувати випадковість); %s" % (
                     "$%.2f" % cpa14, b14, nums)}
        elif b14 < 5 or cpa14 is None or not mcpa:
            v = {"v": "no", "short": "мало записів", "why": "мало записів за 14 зрілих днів (%d, треба ≥5) — рано судити; %s" % (b14, nums)}
        elif cpa14 > 0.9 * mcpa:
            v = {"v": "no", "short": "не кращий за менеджера", "why": "не кращий за менеджера (треба ≤0.9×): " + nums}
        elif freq is not None and freq >= 1.8:
            v = {"v": "no", "short": "частота", "why": "частота %.2f ≥ 1.8 — спершу новий креатив" % freq}
        elif cd and not created_evt:
            since = (T - datetime.date.fromisoformat(cd)).days
            up = bool(chg.get("from") and chg.get("to") and chg["to"] > chg["from"])
            if since < 3:
                v = {"v": "wait", "until": D(3 - since), "why": "бюджет мінявся %s — чекати 3 дні; %s" % (ddm(cd), nums)}
            elif up and cd > D(-4):
                u = (datetime.date.fromisoformat(cd) + datetime.timedelta(days=5)).isoformat()
                v = {"v": "wait", "until": u, "why": "після підняття %s ще мало днів із дозрілими записами; %s" % (ddm(cd), nums)}
            elif up:
                b_lo = (datetime.date.fromisoformat(cd) - datetime.timedelta(days=7)).isoformat()
                b_hi = (datetime.date.fromisoformat(cd) - datetime.timedelta(days=1)).isoformat()
                s0, l0, bb0 = _agg_days(h, b_lo, b_hi); s1, l1, _ = _agg_days(h, cd, D(-1))
                sm, _, bm = _agg_days(h, cd, D(-2))
                cs0 = cl0 = cs1 = cl1 = 0
                for oid, o in H.items():
                    if oid == aid or own(oid, o) != m:
                        continue
                    x = _agg_days(o.get("days"), b_lo, b_hi); y = _agg_days(o.get("days"), cd, D(-1))
                    cs0 += x[0]; cl0 += x[1]; cs1 += y[0]; cl1 += y[1]
                if l0 and l1:
                    d_own = (s1 / l1) / (s0 / l0) - 1
                    d_ctl = ((cs1 / cl1) / (cs0 / cl0) - 1) if cl0 and cl1 else 0
                    cpa0, cpa1 = (s0 / bb0 if bb0 else None), (sm / bm if bm else None)
                    if d_own - d_ctl > 0.20 or (cpa0 and cpa1 and cpa1 > 1.3 * cpa0):
                        v = {"v": "no", "short": "після підняття гірше", "why": "після підняття %s погіршився: ціна ліда %+.0f%% (сусіди %+.0f%%), запис %s→%s" % (
                            ddm(cd), 100 * d_own, 100 * d_ctl, ("$%.2f" % cpa0) if cpa0 else "—", ("$%.2f" % cpa1) if cpa1 else "—")}
        if v is None:
            step = 0.3 if (b14 >= 10 and cpa14 <= 0.7 * mcpa) else 0.2
            v = {"v": "up", "pct": round(100 * step), "to": round(bud * (1 + step)),
                 "why": "%s; частота %s" % (nums, freq if freq is not None else "—")}
        v["chg"] = (dict(chg, created=True) if created_evt else chg) if cd else None
        res[aid] = v
    return res

def build_lifecycle(out):
    """Життєвий цикл кожного активного ад-сета з бюджетом: вік, днів на поточному
    бюджеті, CPL за 3/7 днів, CPL ДО і ПІСЛЯ останньої зміни бюджету (з adsHist)
    і ВЕРДИКТ масштабування. Рахується один раз тут — сайт і Telegram-бриф лише
    показують, щоб рекомендації ніде не розходились."""
    sc = out.get("scaling"); hist = out.get("adsHist") or {}
    if not sc:
        return None
    td = datetime.date.fromisoformat(TODAY)
    d3s = (td - datetime.timedelta(days=2)).isoformat()
    d7s = (td - datetime.timedelta(days=6)).isoformat()
    # базова лінія для нових РК: CPL менеджера за останні 7 днів
    mcpl = {}
    for m, node in out["managers"].items():
        sp = ld = 0
        for i, d in enumerate(node.get("dates") or []):
            if d >= d7s:
                sp += (node["spend"][i] or 0); ld += (node["leads"][i] or 0)
        mcpl[m] = round(sp / ld, 2) if ld else None
    _key = lambda a: (a.get("m"), a.get("campaign"), a.get("adset"))
    d7map = {_key(a): a for a in (out.get("adsets", {}).get("d7") or [])}
    momap = {_key(a): a for a in (out.get("adsets", {}).get("month") or [])}
    # запобіжник атрибуції: якщо на ад-сети менеджера сіло <60% його записів за
    # 7 днів (сира вкладка відстає) — адсет-CPA завищена, вердикти по CPA не робимо
    as_bk7 = {}
    for a in (out.get("adsets", {}).get("d7") or []):
        as_bk7[a["m"]] = as_bk7.get(a["m"], 0) + (a.get("book") or 0)
    def _unrel(m):
        c = out["managers"].get(m, {}).get("bookings7d") or 0
        return c >= 5 and as_bk7.get(m, 0) < c * 0.6
    res = []
    for s in sc:
        m = s["m"]; aid = str(s.get("id") or "")
        h = (hist.get(aid) or {}).get("days") or {}
        a7 = d7map.get(_key(s)); amo = momap.get(_key(s))
        chk = (check_usd_node(m) or {}).get("usd")
        created = s.get("created")
        chg = s.get("chg") or None
        chg_date = (chg or {}).get("date")
        if chg_date and created and chg_date < created:
            chg_date = None                 # подія старша за ад-сет — не його
        since = chg_date or created
        age = ((td - datetime.date.fromisoformat(created)).days + 1) if created else None
        days_at = (td - datetime.date.fromisoformat(since)).days if since else None
        sp3, ld3, cpl3 = _range_cpl(h, d3s, TODAY)
        sp7h, ld7, cpl7 = _range_cpl(h, d7s, TODAY)
        cplB = cplA = None; ldB = ldA = 0
        if chg_date:
            _cd = datetime.date.fromisoformat(chg_date)
            _, ldB, cplB = _range_cpl(h, (_cd - datetime.timedelta(days=7)).isoformat(),
                                      (_cd - datetime.timedelta(days=1)).isoformat())
            _, ldA, cplA = _range_cpl(h, chg_date, TODAY)
        unrel = _unrel(m)
        freq = (a7 or {}).get("freq")
        book7 = None if unrel else (a7 or {}).get("book")
        cpa7 = None if unrel else (a7 or {}).get("cpa")
        cpaM = None if unrel else (amo or {}).get("cpa")
        cplM = (amo or {}).get("cpl")
        spend7 = (a7 or {}).get("spend") if a7 else sp7h
        budget = s.get("budget") or 0
        base = mcpl.get(m)
        up = ("$%.0f -> $%.2f–$%.2f/день" % (budget, budget * 1.25, budget * 1.3)) if budget else "+20–30%"
        # ---- вердикт: смерть -> деградація -> нова -> черга/частота -> дорого -> масштабуй
        if str(m).startswith("Инста"):
            v = ("inst", "g", "можна обережно +20%: контролюй Direct")
        elif age is not None and age <= 3:
            if ld3 == 0 and sp3 >= 2 * (budget or 10):
                v = ("new_dead", "r", "нова РК: $%.0f за %d дн. і 0 лідів — вимкни або перезбери" % (sp3, age))
            elif cpl3 is not None and base and cpl3 <= base * 1.2:
                v = ("new_ok", "g", "нова РК працює: CPL $%.2f (норма менеджера $%.2f) — хай вчиться" % (cpl3, base))
            elif cpl3 is not None and base and cpl3 > base * 1.5 and sp3 >= (budget or 10):
                v = ("new_costly", "y", "нова РК: CPL $%.2f проти $%.2f у менеджера — дорого, глянь завтра" % (cpl3, base))
            else:
                v = ("new_test", "y", "нова РК (%d дн.) — ще тест, не чіпай" % (age or 0))
        elif (chg_date and days_at is not None and days_at >= 2 and ldA >= 5
              and cplB is not None and cplA is not None and cplA >= cplB * 1.4):
            _amt = (" ($%.0f -> $%.0f, %s)" % (chg["from"], chg["to"], _dd(chg_date))
                    if (chg or {}).get("from") and (chg or {}).get("to") else " (%s)" % _dd(chg_date))
            v = ("degrade", "r", "CPL виріс після зміни бюджету%s: $%.2f -> $%.2f — відкоти або дублюй на $10" % (_amt, cplB, cplA))
        elif days_at is not None and days_at < 2:
            v = ("wait", "y", "остання зміна %s — зачекай 2 повні дні" % _dd(since))
        elif freq is not None and freq >= 2.2:
            v = ("freq", "y", "частота %.1f — спершу свіжий креатив" % freq)
        elif (spend7 or 0) >= 25 and book7 == 0:
            v = ("no_book", "r", "$%.0f за 7 днів і 0 записів — не масштабуй" % (spend7 or 0))
        elif chk and cpa7 is not None and cpa7 >= chk * 0.25:
            v = ("cpa_high", "r", "запис $%.2f — ≥25%% чека, спершу здешевити" % cpa7)
        elif chk and cpa7 is not None and cpa7 >= chk * 0.15:
            v = ("cpa_warn", "y", "запис $%.2f — дорожче 15%% чека, не масштабуй" % cpa7)
        elif cpl7 is not None and cplM is not None and cpl7 >= cplM * 1.3:
            v = ("cpl_grow", "y", "CPL росте: $%.2f (7д) проти $%.2f (місяць) — онови креатив, не бюджет" % (cpl7, cplM))
        elif (chg_date and cplB is not None and cplA is not None and ldA >= 5
              and cplA <= cplB * 1.15 and cpa7 is not None and (book7 or 0) >= 2):
            v = ("holds", "g", "тримає після зміни (CPL $%.2f -> $%.2f) — можна ще %s" % (cplB, cplA, up))
        elif cpa7 is not None and (book7 or 0) >= 2:
            v = ("scale_ok", "g", "можна %s" % up)
        else:
            v = ("few_data", "y", "мало записів для висновку — не чіпай")
        res.append({"m": m, "id": aid, "adset": s["adset"], "campaign": s.get("campaign"),
                    "budget": s.get("budget"), "lvl": s.get("lvl"),
                    "created": created, "age": age, "chg": chg if chg_date else None,
                    "since": since, "daysAt": days_at,
                    "spend3": sp3, "leads3": ld3, "cpl3": cpl3,
                    "spend7": round(spend7 or 0, 2), "cpl7": cpl7, "cplM": cplM,
                    "cplBefore": cplB, "cplAfter": cplA, "leadsAfter": ldA,
                    "freq": freq, "book7": book7, "cpa7": cpa7, "cpaM": cpaM,
                    "unrel": unrel,
                    "verdict": {"code": v[0], "cls": v[1], "text": v[2]}})
    return res

# ---------------- АЛЕРТИ ----------------
# Правило Ірини (06.10.2026): алерт = тільки те, що ЗАРАЗ втрачає гроші, і лише з фактами:
# цифра -> норма МІСТА -> причина -> дія. Зелених («можна масштабувати») тут немає.
# Норма — не «% чека» і не власна історія менеджера (так хронічно дорогий менеджер виглядав
# «нормальним»), а всі менеджери Ірини в тому ж місті за 30 днів.
# Записи: менеджер — за фактом адміна і лише по днях, які адмін уже заповнив; ад-сет — за
# CRM (ліди, старші за 2 дні — лаг позначок). Сайт і Telegram-бриф показують цей самий список.
ALERT_CPA_X   = 1.3   # запис менеджера ≥ на 30% дорожчий за норму міста (міста без CPA_THR)
# Пороги ціни запису менеджера (Ірина, 08.10.2026, приблизні): (🟡 понад, 🔴 понад), $.
# Факт адміна, вкладка «7 днів» по заповнених днях. Минськ/Барселона окремо не задані — як Прага/Париж.
CPA_THR = {"Прага": (12, 17), "Минск": (12, 17), "Париж": (15, 20), "Барселона": (15, 20)}
ALERT_BOOK0_X = 3     # ад-сет без жодного запису при витратах ≥ 3 цін запису міста
ALERT_LEAD0_X = 4     # без лідів при витратах ≥ 4 цін ліда менеджера (шанс випадковості ~2%)

def build_alerts(out):
    M = out.get("managers") or {}; FD = out.get("factDaily") or {}; H = out.get("adsHist") or {}
    td = datetime.date.fromisoformat(TODAY)
    D = lambda k: (td + datetime.timedelta(days=k)).isoformat()
    dd = lambda s: "%s.%s" % (s[8:10], s[5:7])
    shift = lambda s, k: (datetime.date.fromisoformat(s) + datetime.timedelta(days=k)).isoformat()
    direct = (NB_INST_MGR, INST_MGR_PARIS, INST_MGR_PRAGUE)     # ліди в Direct — Meta їх не бачить
    live = [m for m, n in M.items() if not n.get("hide") and not n.get("end")]

    def mser(m, lo, hi):
        n = M[m]; s = l = 0.0
        for i, d in enumerate(n.get("dates") or []):
            if lo <= d <= hi:
                s += n["spend"][i] or 0; l += n["leads"][i] or 0
        return s, l

    def fact(m, lo, hi):
        return sum(v or 0 for d, v in (FD.get(m) or {}).items() if lo <= d <= hi)

    def last_fd(m):
        ks = [d for d in (FD.get(m) or {}) if d < TODAY]
        return max(ks) if ks else None

    # ад-сети з власником ПО ДНЯХ (РК переходили між менеджерами — CAMP_MOVE)
    act = {(a["m"], a["adset"]): a for a in (out.get("adsets", {}).get("d7") or []) if a.get("act")}
    def adset_rows(lo, hi):
        res = {}
        for aid, r in H.items():
            owner = camp_mgr(r.get("campaign"), TODAY, r.get("m"))
            for d, v in (r.get("days") or {}).items():
                if lo <= d <= hi and camp_mgr(r.get("campaign"), d, r.get("m")) == owner:
                    e = res.setdefault(aid, {"m": owner, "adset": r.get("adset"), "s": 0.0, "l": 0, "b": 0})
                    e["s"] += v[0] or 0; e["l"] += v[1] or 0; e["b"] += (v[2] if len(v) > 2 else 0) or 0
        return res
    mat_lo, mat_hi = D(-8), D(-2)            # ліди, старші за 2 дні: CRM-позначки вже стоять
    mature = adset_rows(mat_lo, mat_hi)
    crm30 = adset_rows(D(-32), D(-3))
    last7 = adset_rows(D(-6), D(0))

    city = {}
    for m in live:
        city.setdefault(M[m].get("city"), []).append(m)
    norm = {}
    for c, ms in city.items():
        filled = [last_fd(m) for m in ms if last_fd(m)]
        if not filled:
            continue
        end = min(filled); lo = shift(end, -29)
        S = L = B = 0.0
        for m in ms:
            s, l = mser(m, lo, end); S += s; L += l; B += fact(m, lo, end)
        cs = sum(e["s"] for e in crm30.values() if e["m"] in ms)
        cb = sum(e["b"] for e in crm30.values() if e["m"] in ms)
        norm[c] = {"end": end, "cpa": S / B if B else None, "cpl": S / L if L else None,
                   "conv": B / L if L else None, "crm": cs / cb if cb else None}

    def cpl_norm(m):
        s, l = mser(m, D(-30), D(-1))
        return s / l if l else None

    alerts, in_mgr = [], set()
    for m in live:
        # Instagram Direct (Таня НВ, Инста): лідів як таких немає — лише кількість і записи
        # з реєстру адміна, без CRM і ад-сетів; в алерти не йдуть (Ірина, 08.10)
        if m in direct:
            continue
        c = M[m].get("city"); nm = norm.get(c) or {}; e = last_fd(m)
        # вікно = вкладка «7 днів» дашборда, але тільки дні, які адмін уже заповнив
        # (сьогоднішні витрати без внесених записів завищують ціну — Ірина, 06.10)
        lo = D(-7)
        if not nm.get("cpa") or not e or e < lo:
            continue
        s, l = mser(m, lo, e); b = fact(m, lo, e)
        thr = CPA_THR.get(c)
        if s < 2 * (thr[0] if thr else nm["cpa"]):
            continue                      # замало витрат, щоб судити
        cpa = s / b if b else None
        if thr:                           # абсолютні пороги міста: 🟡 / 🔴
            if b and cpa <= thr[0]:
                continue
            lvl = "r" if (not b or cpa > thr[1]) else "y"
        else:
            if b and cpa < ALERT_CPA_X * nm["cpa"]:
                continue
            lvl = "r"
        cpl = s / l if l else None; conv = b / l if l else None
        # причина: ліди дорожчі за норму міста чи з лідів менше записів
        why = []
        if cpl and nm.get("cpl"):
            why.append("ліди $%.2f (норма $%.2f)" % (cpl, nm["cpl"]))
        if conv is not None and nm.get("conv"):
            why.append("з лідів записується %.0f%% (норма %.0f%%)" % (100 * conv, 100 * nm["conv"]))
        dear_leads = bool(cpl and nm.get("cpl") and cpl >= 1.2 * nm["cpl"])
        low_conv = bool(conv is not None and nm.get("conv") and conv <= 0.8 * nm["conv"])
        if low_conv and not dear_leads:
            act_txt = "ліди не доходять до запису — глянь статуси в CRM (не прочитано / сміття) і якість аудиторії"
        elif dear_leads and not low_conv:
            act_txt = "дорогі ліди — креатив або аудиторія; бюджет не піднімати"
        else:
            act_txt = "і ліди дорожчі, і записів з них менше — не масштабувати"
        # активні ад-сети менеджера (CRM, ліди старші за 2 дні); ⚠ — ті, що тягнуть ціну вгору
        bad = []
        crm_n = nm.get("crm"); flagged = False
        for aid, a in sorted(mature.items(), key=lambda kv: -kv[1]["s"]):
            if a["m"] != m or (m, a["adset"]) not in act or a["s"] < 10:
                continue
            worse = bool(crm_n) and ((a["b"] == 0 and a["s"] >= crm_n) or
                                     (a["b"] and a["s"] / a["b"] >= 1.5 * crm_n))
            if worse and a["b"] == 0:
                in_mgr.add(aid)
            flagged = flagged or worse
            bad.append("%s%s — $%.0f, %d лідів, %s" % (
                "⚠ " if worse else "", a["adset"], a["s"], a["l"],
                ("%d зап. ($%.0f за запис)" % (a["b"], a["s"] / a["b"])) if a["b"] else "0 записів"))
        bad = bad[:4]
        if bad:
            bad.insert(0, "ад-сети за CRM, ліди %s–%s (норма %s за CRM $%.0f):"
                       % (dd(mat_lo), dd(mat_hi), c, crm_n or 0))
        if flagged:
            act_txt += "; почни з ад-сетів, позначених ⚠"
        # чи позначає менеджер записи в CRM (якщо ні — ціни по ад-сетах завищені)
        bd = M[m].get("bookingsDay") or []
        crm_b = sum((bd[i] or 0) for i, d in enumerate(M[m].get("dates") or []) if shift(e, -29) <= d <= e and i < len(bd))
        fct_b = fact(m, shift(e, -29), e)
        note = ("у CRM позначено лише %d%% записів адміна — ціна запису по ад-сетах завищена"
                % round(100 * crm_b / fct_b)) if fct_b >= 5 and crm_b < 0.7 * fct_b else ""
        head = ("запис $%.2f" % cpa) if b else "0 записів"
        thr_t = ("; поріг %s: 🟡 >$%d, 🔴 >$%d" % (c, thr[0], thr[1])) if thr else ""
        text = ("%s — %s за %s–%s (%d зап., факт адміна, витрати $%.0f); норма %s $%.2f (30 дн.)%s"
                % (m, head, dd(lo), dd(e), b, s, c, nm["cpa"], thr_t))
        html = ("<b>%s</b> — <b>%s</b> за %s–%s (%d зап., факт адміна, витрати $%.0f); норма %s $%.2f (30 дн.)%s"
                % (m, head, dd(lo), dd(e), b, s, c, nm["cpa"], thr_t))
        alerts.append({"kind": "mgr_cpa", "lvl": lvl, "m": m, "text": text, "html": html,
                       "why": "; ".join(why), "act": act_txt, "adsets": bad, "note": note})

    for aid, a in sorted(mature.items(), key=lambda kv: -kv[1]["s"]):
        m = a["m"]; nm = norm.get((M.get(m) or {}).get("city")) or {}
        if aid in in_mgr or m not in live or m in direct or (m, a["adset"]) not in act or not nm.get("crm"):
            continue
        if a["b"] == 0 and a["l"] > 0 and a["s"] >= ALERT_BOOK0_X * nm["crm"]:
            exp = a["s"] / nm["crm"]
            t = ("%s · %s — $%.0f, %d лідів за %s–%s і 0 записів у CRM; за ціною запису %s ($%.0f) мало б бути ~%.0f"
                 % (m, a["adset"], a["s"], a["l"], dd(mat_lo), dd(mat_hi), M[m].get("city"), nm["crm"], exp))
            alerts.append({"kind": "adset_book0", "m": m, "text": t, "html": t.replace(m + " · ", "<b>%s</b> · " % m, 1),
                           "act": "вимкнути або замінити креатив / аудиторію", "adsets": [], "why": "", "note": ""})

    dead = set()
    for aid, a in last7.items():
        m = a["m"]
        if m not in live or m in direct or (m, a["adset"]) not in act:
            continue
        cn = cpl_norm(m)
        if cn and a["l"] == 0 and a["s"] >= ALERT_LEAD0_X * cn:
            dead.add((m, a["adset"]))
            t = ("%s · %s — $%.2f за %s–%s і 0 лідів; за ціною ліда $%.2f мало б бути ~%.0f"
                 % (m, a["adset"], a["s"], dd(D(-6)), dd(D(0)), cn, a["s"] / cn))
            alerts.append({"kind": "lead0", "m": m, "text": t, "html": t.replace(m + " · ", "<b>%s</b> · " % m, 1),
                           "act": "вимкнути або замінити креатив", "adsets": [], "why": "", "note": ""})
    for cr in (out.get("creatives", {}).get("d7") or []):
        m = cr.get("m")
        if not cr.get("act") or m not in live or m in direct or (m, cr.get("adset")) in dead:
            continue
        cn = cpl_norm(m)
        if cn and (cr.get("leads") or 0) == 0 and (cr.get("spend") or 0) >= ALERT_LEAD0_X * cn:
            t = ("%s · креатив «%s» (%s) — $%.2f за 7 дн. і 0 лідів; за ціною ліда $%.2f мало б бути ~%.0f"
                 % (m, cr["name"], cr.get("adset"), cr["spend"], cn, cr["spend"] / cn))
            alerts.append({"kind": "lead0", "m": m, "text": t, "html": t.replace(m + " · ", "<b>%s</b> · " % m, 1),
                           "act": "вимкнути креатив", "adsets": [], "why": "", "note": ""})
    # червоні першими, жовті (запис між порогами міста) — після них
    alerts.sort(key=lambda a: a.get("lvl") == "y")
    return alerts

# ---------------- MAIN ----------------
def main():
    rows = fetch_meta()
    has_acc = any("account_id" in r for r in rows)
    if has_acc:
        matched = [r for r in rows if any(x in str(r.get("account_id", "")) for x in ACCOUNTS)]
        if matched:
            rows = matched
    # діагностика: які кампанії взагалі віддала Meta (06.10 нова Instagram-РК Тані
    # «2.10_Instagram_повідомлення_Tanya» не з'являлась на дашборді — треба бачити чому)
    meta_camps = {}
    _d7s = (datetime.date.fromisoformat(TODAY) - datetime.timedelta(days=6)).isoformat()
    for r in rows:
        _e = meta_camps.setdefault((str(r.get("account_id") or ""), str(r.get("campaign") or "")),
                                   {"sp7": 0.0, "last": ""})
        _dd_ = str(r.get("date") or "")[:10]
        if num(r.get("spend")) > 0 and _dd_ > _e["last"]:
            _e["last"] = _dd_
        if _dd_ >= _d7s:
            _e["sp7"] += num(r.get("spend"))

    with open(DATA_FILE, encoding="utf-8") as f:
        cur = json.load(f)

    # нові менеджери: створюємо вузол при першому запуску; місто завжди синхронізуємо
    # з MANAGER_BOOTSTRAP (виправлення міста в коді підтягується і для існуючих вузлів)
    for m, meta in MANAGER_BOOTSTRAP.items():
        if m not in cur["managers"]:
            cur["managers"][m] = {"city": meta["city"], "start": meta["start"]}
            print("новий менеджер у data.json:", m)
        elif cur["managers"][m].get("city") != meta["city"]:
            print("місто виправлено:", m, cur["managers"][m].get("city"), "->", meta["city"])
            cur["managers"][m]["city"] = meta["city"]
        # дата старту теж з коду: вузол Сюзанни лишився від перейменованої картки Даника
        # зі стартом 12.09 -> «вересень» показував 19 днів замість 7 (з 24.09)
        if cur["managers"][m].get("start") != meta["start"]:
            print("старт виправлено:", m, cur["managers"][m].get("start"), "->", meta["start"])
            cur["managers"][m]["start"] = meta["start"]

    # кампанії Юлианы з кабінету Ірини — додатковий фільтр для сирих вкладок Барселони
    barca_camps = {str(r.get("campaign") or "") for r in rows
                   if classify(r.get("campaign")) == ("lead", BARCA_MGR)}
    if barca_camps:
        print("кампанії Барселони в кабінеті:", ", ".join(sorted(barca_camps)))

    lead_spend = {m: {} for m in cur["managers"]}
    lead_leads = {m: {} for m in cur["managers"]}
    camp_days = {}   # кампанія -> {"m": менеджер, "days": {дата: [spend, leads]}} — для місячного звіту
    for r in rows:
        kind, m = classify(r.get("campaign"))
        if m is None or m not in cur["managers"]:
            continue
        d = str(r.get("date"))[:10]
        if not camp_active_on(r.get("campaign"), d):
            continue        # до передачі РК — ліди/витрати іншого менеджера
        m = camp_mgr(r.get("campaign"), d, m)
        if m not in cur["managers"]:
            continue
        sp = round(num(r.get("spend")), 4); ld = int(num(r.get("actions_lead")))
        lead_spend[m][d] = lead_spend[m].get(d, 0.0) + sp
        lead_leads[m][d] = lead_leads[m].get(d, 0) + ld
        cn = str(r.get("campaign") or "")
        if cn:
            cd_ = camp_days.setdefault(cn, {"m": m, "days": {}}).setdefault("days", {}).setdefault(d, [0.0, 0])
            cd_[0] += sp; cd_[1] += ld

    # ліди Instagram-РК нового кабінету — з реєстру НВ («новые заявки» за день).
    # Meta для цілі «повідомлення/профіль» лідів не віддає, тому підставляємо лише
    # там, де в Meta 0 — подвоєння неможливе.
    try:
        _rl = admin_fact().get("leadsDaily") or {}
    except Exception as e:
        _rl = {}; print("  ліди з реєстру FAIL ->", str(e)[:80])
    for m in REG_LEADS_MGR:
        if m not in lead_leads:
            continue
        n_ = 0
        for d, v in (_rl.get(m) or {}).items():
            if not lead_leads[m].get(d):
                lead_leads[m][d] = int(v); n_ += int(v)
        if n_:
            print("  %s: %d лідів з реєстру НВ (Meta їх не бачить)" % (m, n_))

    # ліди Instagram Direct — вручну від Ірини (Meta їх не бачить як lead-екшн)
    for m, days in INST_MANUAL.items():
        if m in lead_leads:
            for d, v in days.items():
                lead_leads[m][d] = lead_leads[m].get(d, 0) + int(v.get("l", 0))

    # дні, яких Meta цього разу не віддала (ліміт запитів, кеш ще не заповнений) — зі старого data.json
    if DAILY_MISSING:
        kept_d = 0
        for m, n in cur["managers"].items():
            if m not in lead_spend:
                continue
            ds = n.get("dates") or []; sp = n.get("spend") or []; ld = n.get("leads") or []
            for i, d in enumerate(ds):
                if d in DAILY_MISSING and i < len(sp):
                    lead_spend[m][d] = sp[i] or 0
                    lead_leads[m][d] = ld[i] if i < len(ld) else 0
                    kept_d += 1
        print("  денні ряди: %d днів (%d днів-менеджерів) взято зі старого data.json" % (len(DAILY_MISSING), kept_d))

    # ЗАПОБІЖНИК: якщо Meta не віддала ЖОДНИХ витрат (22–24.08.2026: graph впав на
    # «забагато даних», а у Windsor від'єднаний FB-акаунт) — не затираємо історію
    # нулями, а лишаємо денні ряди зі старого data.json. Записи/ад-сети/креативи
    # оновлюються як завжди; у шапці сайту джерело буде позначене «-stale».
    if not any(v for days in lead_spend.values() for v in days.values()):
        kept = 0
        for m, n in cur["managers"].items():
            ds = n.get("dates") or []; sp = n.get("spend") or []; ld = n.get("leads") or []
            for i, d in enumerate(ds):
                s_ = sp[i] if i < len(sp) else 0
                l_ = ld[i] if i < len(ld) else 0
                if s_ or l_:
                    lead_spend.setdefault(m, {})[d] = s_
                    lead_leads.setdefault(m, {})[d] = l_
                    kept += 1
        if kept:
            print("!!! Meta не віддала витрат — денні ряди взято зі старого data.json (%d днів)" % kept)
            META_SOURCE["used"] += "-stale"
        else:
            print("!!! Meta не віддала витрат і в старому data.json їх теж немає")

    out = json.loads(json.dumps(cur))
    out["updated"] = datetime.datetime.now(TZ).replace(microsecond=0).isoformat()
    out["metaSource"] = META_SOURCE["used"]   # graph | windsor — видно в шапці сайту
    out["metaToken"]  = meta_token_info()     # алерт «токен протух / закінчується» на сайті й у брифі
    out["periodNote"] = "оновлюється кожні 2 год ~7:25–19:25 + ~22:25 за Прагою (вночі пауза)"
    out["factBookings"] = FACT_BOOKINGS   # факт адміністратора -> вкладка «<Місяць> (факт)»

    # ---- Кампанійний зріз (для місячного звіту керівництву): дати запуску/зупинки,
    # днів роботи, витрати/заявки по поточному й попередньому місяцях ----
    _mp = TODAY[:7]
    _pme2 = datetime.date.fromisoformat(TODAY).replace(day=1) - datetime.timedelta(days=1)
    _pp = _pme2.isoformat()[:7]
    _yst = (datetime.date.fromisoformat(TODAY) - datetime.timedelta(days=1)).isoformat()
    camps = []
    for cn, c in camp_days.items():
        ds = {d: v for d, v in c["days"].items() if v[0] > 0}
        if not ds:
            continue
        alld = sorted(ds)
        def _agg(pref, _ds=ds):
            sp = round(sum(v[0] for d, v in _ds.items() if d.startswith(pref)), 2)
            ld = sum(v[1] for d, v in _ds.items() if d.startswith(pref))
            return {"spend": sp, "leads": ld, "days": sum(1 for d in _ds if d.startswith(pref)),
                    "cpl": round(sp / ld, 2) if ld else None}
        camps.append({"name": cn, "m": c["m"], "start": alld[0], "stop": alld[-1],
                      "active": alld[-1] >= _yst,
                      "month": _agg(_mp), "pmonth": _agg(_pp)})
    camps.sort(key=lambda x: -(x["month"]["spend"] or x["pmonth"]["spend"] or 0))
    out["campaigns"] = camps
    print("кампанійний зріз: %d кампаній (%d активних)" % (len(camps), sum(1 for c in camps if c["active"])))

    # Meta-side per manager (bookings carried for now; refined below)
    for m, node in out["managers"].items():
        dates = daterange(node["start"], TODAY)
        spend = [round(lead_spend[m].get(d, 0.0), 2) for d in dates]
        leads = [lead_leads[m].get(d, 0) for d in dates]
        cpl = [(round(spend[i] / leads[i], 2) if leads[i] > 0 else None) for i in range(len(dates))]
        tot_s = round(sum(spend), 2); tot_l = sum(leads)
        node["dates"] = dates; node["spend"] = spend; node["leads"] = leads; node["cpl"] = cpl
        node["totalSpend"] = tot_s; node["totalLeads"] = tot_l
        node["avgCpl"] = round(tot_s / tot_l, 2) if tot_l > 0 else None
        node.pop("instSpend", None)   # інста тепер окремі картки, а не рядок у Діани/Аліси
        node["check"] = check_usd_node(m)   # середній чек для ROAS (None = не показуємо)
        if m in (INST_MGR_PARIS, INST_MGR_PRAGUE):
            # Инста Париж вимкнена вручну (Ірина, 19.07); решта — авто по витратах вчора/сьогодні
            node["act"] = (m != INST_MGR_PARIS) and bool(sum(spend[-2:]) > 0)
        if m in MANAGER_OFF:
            node["act"] = False           # картка сіра і в кінці (Вика, 26.08)
        if m in MANAGER_HIDE:
            node["hide"] = True           # сайт/бриф не показують зовсім
        else:
            node.pop("hide", None)
        if m in MANAGER_END:
            node["end"] = MANAGER_END[m]  # картка лише в періодах до цієї дати
        else:
            node.pop("end", None)

    # Bookings from the sheet (defensive: keep carried values on any problem)
    try:
        bk = compute_bookings(barca_camps)
    except Exception as e:
        print("BOOKINGS step failed entirely -> carrying over:", e); bk = None
    if bk:
        # day-baseline snapshot kept inside data.json under "_baseline" (site ignores it).
        # bookingsOld1d = booked-old leads that appeared since the first run of today.
        baseline = cur.get("_baseline") or {}
        base_same_day = (baseline.get("date") == TODAY)
        base_old = baseline.get("old") or {}
        new_base_old = dict(base_old)   # carry entries for managers we don't refresh this run
        for m, v in bk.items():
            if m in out["managers"] and v["leads_seen"] > 0:
                node = out["managers"][m]
                node["bookings"] = v["bookings"]
                node["bookings7d"] = v["bookings7d"]
                node["bookings3d"] = v.get("bookings3d", 0)
                node["bookings1d"] = v["bookings1d"]
                node["bookingsYest"] = v["bookingsYest"]
                node["bookingsMonth"] = v["bookingsMonth"]
                node["bookingsPrevMonth"] = v.get("bookingsPrevMonth", 0)
                node["q"] = v["q"]                      # lead quality per period
                # записи по днях (за датою СТВОРЕННЯ ліда) — для денних графіків CPA/записів
                _bd = {}
                for L in v.get("leadsQ", []):
                    if L.get("bk") and L.get("cd"):
                        _bd[L["cd"]] = _bd.get(L["cd"], 0) + 1
                node["bookingsDay"] = [_bd.get(d, 0) for d in node.get("dates", [])]
                old_now = set(v["old_keys"])
                if base_same_day and (m in base_old):
                    node["bookingsOld1d"] = len(old_now - set(base_old[m]))
                    new_base_old[m] = base_old[m]          # keep the morning baseline unchanged
                else:
                    node["bookingsOld1d"] = 0              # first snapshot of the day for this mgr
                    new_base_old[m] = sorted(old_now)
        out["_baseline"] = {"date": TODAY, "old": new_base_old}

        # Реєстр «коли позначка запису вперше з'явилась» (_bookReg, сайт його ігнорує).
        # «Записи сьогодні» = записи з першою появою СЬОГОДНІ за місцевим часом (TZ) —
        # стійко до падінь/перезапусків, на відміну від старого порівняння зі знімком дня.
        # Міграція: при першій появі реєстру існуючі записи датуються "" і не рахуються.
        reg = cur.get("_bookReg") or {}
        today_local = datetime.datetime.now(TZ).date().isoformat()
        new_reg = dict(reg)   # менеджери, яких цей запуск не оновив, зберігають свій реєстр
        # «знято сьогодні» — позначки, що зникли з таблиці протягом дня (скасування,
        # «уже записана», зміна статусу). Накопичується в _bookRemoved за день,
        # щоб Ірина бачила, чому «нових записів сьогодні» поменшало.
        # _bookRegTomb — «тумбстоуни» знятих записів {mgr: {key: перша_дата}}: якщо
        # позначка тимчасово зникла (збій таблиці, рядок-дублікат «Повтор номера»
        # перекрив забукований) і повернулась, відновлюємо стару дату першої появи,
        # щоб старий запис НЕ рахувався «новим сьогодні» (інцидент 05.09: у Діани
        # бриф показав 3 фантомні записи по серпневих лідах). Тумбстоуни живуть 60 дн.
        tomb = dict(cur.get("_bookRegTomb") or {})
        _tomb_cutoff = (datetime.datetime.now(TZ).date()
                        - datetime.timedelta(days=60)).isoformat()
        rem_prev = cur.get("_bookRemoved") or {}
        rem_by = dict(rem_prev.get("byMgr") or {}) if rem_prev.get("date") == today_local else {}
        for m, v in bk.items():
            if m not in out["managers"] or v["leads_seen"] <= 0:
                continue
            booked_set = set(v["booked_keys"])
            mreg = dict(reg.get(m) or {})
            mtomb = dict(tomb.get(m) or {})
            migrate = m not in reg
            removed_now = 0
            for kk, dd in mreg.items():
                if kk not in booked_set:
                    removed_now += 1
                    mtomb[kk] = dd                    # пам'ятаємо першу появу знятого запису
            if removed_now:
                rem_by[m] = rem_by.get(m, 0) + removed_now
            for kk in booked_set:
                if kk not in mreg:
                    mreg[kk] = "" if migrate else mtomb.pop(kk, today_local)
            mreg = {kk: d for kk, d in mreg.items() if kk in booked_set}   # знятий запис -> геть
            new_reg[m] = mreg
            tomb[m] = {kk: d for kk, d in mtomb.items() if (not d) or d >= _tomb_cutoff}
            out["managers"][m]["bookingsToday"] = sum(1 for d in mreg.values() if d == today_local)
            out["managers"][m]["bookingsRemovedToday"] = rem_by.get(m, 0)
        out["_bookReg"] = new_reg
        out["_bookRegTomb"] = tomb
        out["_bookRemoved"] = {"date": today_local, "byMgr": rem_by}

    # Записи Instagram-карток — з INST_MANUAL (незалежно від Google-таблиці)
    _td = datetime.date.fromisoformat(TODAY)
    for m, days in INST_MANUAL.items():
        node = out["managers"].get(m)
        if node is None:
            continue
        tot = b7 = b3 = bY = bM = bPM = b1 = 0
        _ms = (_td - datetime.timedelta(days=1)).replace(day=1); _pms = (_ms - datetime.timedelta(days=1)).replace(day=1)
        for ds, v in days.items():
            b = int(v.get("b", 0))
            if not b:
                continue
            cd = datetime.date.fromisoformat(ds)
            tot += b
            if 1 <= (_td - cd).days <= 7: b7 += b
            if 1 <= (_td - cd).days <= 3: b3 += b
            if cd == _td - datetime.timedelta(days=1): bY += b
            if _ms <= cd < _td: bM += b
            if _pms <= cd < _ms: bPM += b
            if cd == _td: b1 += b
        node["bookings"] = tot; node["bookings7d"] = b7; node["bookings3d"] = b3; node["bookingsYest"] = bY
        node["bookingsMonth"] = bM; node["bookingsPrevMonth"] = bPM
        node["bookings1d"] = b1; node["bookingsToday"] = b1

    # --- Meta-метрики по періодах (CTR / CPM / частота) + ад-сети й креативи по періодах ---
    td = datetime.date.fromisoformat(TODAY)
    yest_s = (td - datetime.timedelta(days=1)).isoformat()
    # лише закриті дні (Ірина, 18.10): сьогоднішній неповний день у періоди не входить
    d3from = (td - datetime.timedelta(days=3)).isoformat()
    d7from = (td - datetime.timedelta(days=7)).isoformat()
    _ymd = td - datetime.timedelta(days=1)
    mstart = _ymd.replace(day=1).isoformat()
    _pme = _ymd.replace(day=1) - datetime.timedelta(days=1)   # попередній календарний місяць
    _pms = _pme.replace(day=1)
    PERIODS = {"yest": (yest_s, yest_s), "d3": (d3from, yest_s), "d7": (d7from, yest_s),
               "month": (mstart, yest_s),
               "pmonth": (_pms.isoformat(), _pme.isoformat()),
               "all": (DATE_FROM, TODAY)}
    try:
        pm = period_metrics(PERIODS)
        for m, node in out["managers"].items():
            if m in pm:
                node["m"] = pm[m]
    except Exception as e:
        print("period metrics failed -> skipping:", e)

    try:
        _prev_tabs = list(((cur.get("_diag") or {}).get("rawTabs") or {}).keys())
        raw_map, raw_ok = fetch_raw_map(barca_camps, _prev_tabs)
    except Exception as e:
        print("raw map failed:", e); raw_map, raw_ok = {}, []

    # ДІАГНОСТИКА атрибуції записів до ад-сетів (сайт це поле ігнорує; читаємо ми з data.json):
    # чому запис не сідає на ад-сет — телефон не в сирій вкладці, чи в сирій нема adset_id.
    if bk:
        diag = {}
        for mgr, v in bk.items():
            booked = [L for L in v.get("leadsQ", []) if L.get("bk")]
            in_raw  = sum(1 for L in booked if raw_map.get(L["ph"]))
            with_as = sum(1 for L in booked if (raw_map.get(L["ph"]) or {}).get("adset_id"))
            # d7-зріз ТОЧНО як у build_adsets: period + adset_id + hit["m"]==mgr.
            # Порівняння d7_with_adset vs d7_adset_same_m покаже, чи винна вимога збігу менеджера;
            # d7_booked vs d7_in_raw покаже, чи сира вкладка відстає по свіжих лідах.
            b7 = [L for L in booked if L.get("cd") and L["cd"] >= d7from]
            b7_in  = sum(1 for L in b7 if raw_map.get(L["ph"]))
            b7_as  = sum(1 for L in b7 if (raw_map.get(L["ph"]) or {}).get("adset_id"))
            b7_asm = sum(1 for L in b7 if (raw_map.get(L["ph"]) or {}).get("adset_id")
                         and (raw_map.get(L["ph"]) or {}).get("m") == mgr)
            diag[mgr] = {"booked": len(booked), "phone_in_raw": in_raw, "with_adset_id": with_as,
                         "raw_rows": sum(1 for h in raw_map.values() if h.get("m") == mgr),
                         "d7_booked": len(b7), "d7_in_raw": b7_in,
                         "d7_with_adset": b7_as, "d7_adset_same_m": b7_asm}
            print("  атрибуція %-6s: d7 booked %d | in_raw %d | adset %d | adset&same_m %d"
                  % (mgr, len(b7), b7_in, b7_as, b7_asm))
        out["_diag"] = {"raw_ok": raw_ok, "attribution": diag, "rawTabs": dict(RAW_STATS),
                        "sheetTabs": list(SHEET_TABS)}
        for _m, _s in RAW_STATS.items():
            print("  сира вкладка %-6s: рядків %d, останній лід %s" % (_m, _s["rows"], _s["last_lead"] or "?"))
        # аудит записів: по даті ЗАПИСУ vs по даті ЛІДА + пропущені формулювання позначок
        ba = {}
        for mgr, v in bk.items():
            a = v.get("bkAudit")
            if not a: continue
            ba[mgr] = dict(a, pm_lead=v.get("bookingsPrevMonth"), m_lead=v.get("bookingsMonth"),
                           total=v.get("bookings"))
            print("  аудит %-6s: лип по даті ЗАПИСУ %d (по даті ліда %d) | без дати %d | пропущено %d %s | ЧУЖІ ліди: лип %d (всього %d)"
                  % (mgr, a["pm_bd"], v.get("bookingsPrevMonth") or 0, a["bd_none"],
                     a["miss"], a["samples"][:3], a.get("pm_others", 0), a.get("others_bk", 0)))
        out["_diag"]["bookAudit"] = ba

    # Реєстр АДМІНІСТРАТОРА (доступ з 04.08) — авто-«факт» записів замість ручних чисел.
    # Рядки таргетолога Ірини по днях: «в запись всего» = записи менеджера за день.
    try:
        af = admin_fact()
        fact = {mk: dict(v) for mk, v in af["monthly"].items()}
        for mk, v in FACT_BOOKINGS.items():
            fact.setdefault(mk, {}).update(v)      # ручні числа мають пріоритет (липень звірений)
        out["factBookings"] = fact
        out["factDaily"] = af["daily"]             # {mgr: {"YYYY-MM-DD": записів}} — для звірок
        out.setdefault("_diag", {})["adminFact"] = {"monthly": af["monthly"], "unmapped": af["unmapped"]}
        print("  адмін-факт: місяці %s | не розпізнані кампанії: %s"
              % (sorted(af["monthly"].keys()), af["unmapped"] or "нема"))
    except Exception as e:
        print("  адмін-факт FAIL ->", str(e)[:120])

    def _merge_periods(field, fresh):
        """Свіжі періоди поверх старих: період, що не отримався, лишається зі
        старими даними (той самий принцип «ніколи не зануляти на помилці»).
        Додатково РЯДКОВИЙ перенос: якщо у свіжому рядку записи/якість не порахувались
        (CRM-вкладка менеджера не прочиталась цього разу), тягнемо їх зі старого рядка
        того ж періоду — разовий збій мосту не має затирати таблиці на «—*»."""
        if not fresh:
            print(field, "failed entirely -> carrying over old ones"); return
        prev = out.get(field)
        if isinstance(prev, dict):        # старий формат (list) просто замінюємо
            rid = ((lambda r: (r.get("m"), r.get("campaign"), r.get("adset"))) if field == "adsets"
                   else (lambda r: (r.get("m"), r.get("name"), r.get("adset"))))
            for per, rows in fresh.items():
                old = {rid(r): r for r in (prev.get(per) or []) if isinstance(r, dict)}
                n = 0
                for r in rows:
                    o = old.get(rid(r))
                    if not o: continue
                    if field == "adsets" and r.get("q") is None and o.get("q") is not None:
                        r["q"] = o["q"]; r["book"] = o.get("book"); r["cpa"] = o.get("cpa"); n += 1
                    elif field == "creatives" and r.get("book") is None and o.get("book") is not None:
                        r["book"] = o.get("book"); r["cpa"] = o.get("cpa"); r["conv"] = o.get("conv"); n += 1
                if n: print("  %s[%s]: перенесено записи/якість зі старих рядків: %d" % (field, per, n))
            merged = dict(prev); merged.update(fresh); fresh = merged
        out[field] = fresh

    try:
        _merge_periods("creatives", build_creatives(PERIODS, yest_s, bk, raw_map, raw_ok))
        out["creativesPeriod"] = "по періодах"
    except Exception as e:
        print("creatives failed -> carrying over old ones:", e)

    try:
        _merge_periods("adsets", build_adsets(PERIODS, yest_s, bk, raw_map, raw_ok))
    except Exception as e:
        print("adsets failed:", e)

    # ---- щоденна історія ад-сетів (adsHist) — фундамент аналітики масштабування ----
    try:
        ah = build_adset_hist(cur, bk, raw_map, raw_ok)
        if ah is not None:
            out["adsHist"] = ah
            print("adsHist: %d ад-сетів, %d днів-рядків"
                  % (len(ah), sum(len(v["days"]) for v in ah.values())))
        else:
            print("adsHist: Meta нічого не віддала -> стара історія лишилась")
    except Exception as e:
        print("adsHist failed -> carrying over:", str(e)[:150])

    # ---- Журнал вимкнень (_offLog): що зникло з активних + метрики й авто-причина
    # на момент вимкнення. Для місячного звіту «що вимкнено і чому». ----
    if META_TOKEN:
        try:
            curA  = {str(x["id"]): str(x.get("name") or "") for x in _graph_all("adsets", "id,name,effective_status") if x.get("effective_status") == "ACTIVE"}
            curAd = {str(x["id"]): str(x.get("name") or "") for x in _graph_all("ads",    "id,name,effective_status") if x.get("effective_status") == "ACTIVE"}
            prevS = cur.get("_activeSnap") or {}
            offlog = list(cur.get("_offLog") or [])
            def _reason(row, chk):
                if not row: return ""
                if row.get("freq") is not None and row["freq"] >= 2.5:
                    return "частота %.1f — вигорів" % row["freq"]
                if chk and row.get("cpa") is not None and row["cpa"] >= chk * 0.25:
                    return "запис $%.0f — ≥25%% чека" % row["cpa"]
                if (row.get("spend") or 0) >= 25 and not (row.get("book") or 0):
                    return "$%.0f за 7 днів без записів" % row["spend"]
                return ""
            for typ, prev_map, cur_map, rows7, key in (
                    ("адсет",   prevS.get("adsets") or {}, curA,  out.get("adsets", {}).get("d7") or [],    "adset"),
                    ("креатив", prevS.get("ads")    or {}, curAd, out.get("creatives", {}).get("d7") or [], "name")):
                for _id, nm in prev_map.items():
                    if _id in cur_map or not nm:
                        continue
                    row = next((r for r in rows7 if r.get(key) == nm), None)
                    chk = (check_usd_node(row["m"]) or {}).get("usd") if row and row.get("m") else None
                    offlog.append({"date": TODAY, "type": typ, "name": nm,
                                   "m": row.get("m") if row else None,
                                   "spend7": row.get("spend") if row else None,
                                   "cpa7": row.get("cpa") if row else None,
                                   "freq7": row.get("freq") if row else None,
                                   "book7": row.get("book") if row else None,
                                   "reason": _reason(row, chk)})
                    print("  ВИМКНЕНО %s: %s (%s)" % (typ, nm, (row or {}).get("m")))
            out["_offLog"] = offlog[-200:]
            out["_activeSnap"] = {"adsets": curA, "ads": curAd}
        except Exception as e:
            print("offLog failed ->", str(e)[:120])

    # бюджети + історія їх змін для блоку «Масштабування» (падає м'яко, старе лишається)
    try:
        sc = fetch_scaling()
        if sc is not None:
            sc_rows, evlog = sc
            out["scaling"] = sc_rows
            print("scaling: %d активних ад-сетів, історія змін є для %d"
                  % (len(sc_rows), sum(1 for x in sc_rows if x["chg"])))
            # budgetLog: ПОВНА історія змін бюджету по object_id (журнал Meta зливаємо
            # зі збереженим — Meta може підрізати старі події). Час — пояс кабінету.
            blog = out.get("budgetLog") or {}
            for oid, evs in evlog.items():
                merged = {e["t"]: e for e in (blog.get(oid) or [])}
                for e in evs:
                    ldt = _activity_local_dt(e["t"])
                    merged[e["t"]] = {"t": e["t"],
                                      "date": ldt.date().isoformat() if ldt else str(e["t"])[:10],
                                      "time": ldt.strftime("%H:%M") if ldt else None,
                                      "from": e["old"], "to": e["new"]}
                blog[oid] = sorted(merged.values(), key=lambda x: x["t"])[-30:]
            out["budgetLog"] = blog
            print("budgetLog: %d обʼєктів, %d подій"
                  % (len(blog), sum(len(v) for v in blog.values())))
    except Exception as e:
        print("scaling failed -> carrying over:", str(e)[:150])

    # ---- життєвий цикл ад-сетів: вердикти масштабування (сайт + Telegram-бриф) ----
    try:
        lc = build_lifecycle(out)
        if lc is not None:
            out["lifecycle"] = lc
            print("lifecycle: %d рядків | %s" % (len(lc), ", ".join(
                "%s:%d" % (c, sum(1 for r in lc if r["verdict"]["code"] == c))
                for c in sorted({r["verdict"]["code"] for r in lc}))))
    except Exception as e:
        print("lifecycle failed -> carrying over:", str(e)[:150])
    try:
        sa = build_scale(out)
        if sa is not None:
            out["scaleAdv"] = sa
            print("scale: " + ", ".join("%s:%d" % (k, sum(1 for x in sa.values() if x["v"] == k))
                                        for k in ("up", "wait", "no", "new")))
    except Exception as e:
        print("scale failed -> carrying over:", str(e)[:150])

    try:
        out["alerts"] = build_alerts(out)
        print("alerts: %d" % len(out["alerts"]))
        for _a in out["alerts"]:
            print("  !", _a["text"])
    except Exception as e:
        print("alerts failed -> carrying over:", str(e)[:150])

    # recompute cpa/conv from (possibly updated) bookings + fresh spend/leads
    for m, node in out["managers"].items():
        b = node.get("bookings") or 0; ts = node["totalSpend"]; tl = node["totalLeads"]
        node["cpa"] = round(ts / b, 2) if b else None
        node["conv"] = round(b / tl * 100, 1) if tl > 0 else None

    _since = (datetime.date.fromisoformat(TODAY) - datetime.timedelta(days=30)).isoformat()
    out.setdefault("_diag", {})["metaCampaigns"] = [
        {"acct": a, "name": n, "m": classify(n)[1], "last": e["last"], "sp7": round(e["sp7"], 2)}
        for (a, n), e in sorted(meta_camps.items()) if e["last"] >= _since]
    for x in out["_diag"]["metaCampaigns"]:
        print("  Meta кампанія [%s] %-40s -> %-12s | остання витрата %s | 7 дн $%.2f"
              % (x["acct"][-4:], x["name"][:40], x["m"], x["last"], x["sp7"]))

    compact = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
    try:
        save_daily_cache()
    except Exception as e:
        print("кеш денних даних не збережено:", str(e)[:120])
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        f.write(compact)
    print("updated", out["updated"], "| bytes", len(compact))
    for m, node in out["managers"].items():
        print("%-12s spend %-8s leads %-4s book %-3s cpa %s"
              % (m, node["totalSpend"], node["totalLeads"], node.get("bookings"), node["cpa"]))

if __name__ == "__main__":
    main()
