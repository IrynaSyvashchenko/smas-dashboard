#!/usr/bin/env python3
"""
Дашборд №2: кабінети ad5 (act_1483053046124984), ad6 (act_1667718068170132) і ad7
(act_1144414661687677) — Стомат Київ
(вініри) + СМАС Відень (+ майбутні СМАС Київ / Тернопіль). Окремий конвеєр, той самий принцип, що й
refresh_dashboard.py: Meta Graph API (METAТОКEN) + Google-таблиця «Лиды Анна Олеговна»
через Apps Script-міст. Пише vena/data.json.

Ірина працює з цим кабінетом З 15.08.2026 — ліди/записи до цієї дати належать
попередньому таргетологу і НЕ рахуються (відсікаємо по created_time ліда).

Env vars (ті самі GitHub Secrets, що й у головного дашборда):
  META_TOKEN   -> Meta Marketing API (токен користувача Ірини; має бачити act_1483053046124984)
  SHEETS_URL   -> Apps Script Web App (міст читає будь-яку таблицю, до якої Ірина має доступ)
  SHEETS_KEY   -> спільний секрет моста
"""
import os, re, json, time, datetime, urllib.request, urllib.parse, urllib.error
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

def _clean_secret(name):
    v = os.environ.get(name, "").strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        v = v[1:-1].strip()
    return v

SHEETS_URL = _clean_secret("SHEETS_URL")
if SHEETS_URL.endswith("/exec/"):
    SHEETS_URL = SHEETS_URL[:-1]
SHEETS_KEY = _clean_secret("SHEETS_KEY")
# Кабінет ad5 бачить профіль Ірини -> окремий токен META_TOKEN_VENA.
# Fallback на META_TOKEN (Анатолій) — на майбутнє, коли буде один спільний токен.
META_TOKEN = _clean_secret("META_TOKEN_VENA") or _clean_secret("META_TOKEN")
# KeyCRM (annsavi-dentalclinic.keycrm.app): з 16.11 ~23:48 Києва ліди форм Meta + Direct Стамбула +
# квіз падають у воронки KeyCRM, і статуси адміни ставлять ТАМ. Google-вкладки лишаються для
# старих лідів; один і той самий лід (телефон ±2 дні) зливається в один рядок.
KEYCRM_KEY   = _clean_secret("KEYCRM_KEY")
KEYCRM_API   = "https://openapi.keycrm.app/v1"
KEYCRM_SINCE = "2026-11-16 00:00:00"      # UTC, день підключення джерел Facebook Leads
KEYCRM_PIPE  = {1: "СМАС Харків", 9: "СМАС Київ", 10: "Тернопіль", 11: "Відень",
                13: "Стамбул", 14: "Стомат Київ", 15: "Стомат Львів"}
GRAPH_API  = "https://graph.facebook.com/v21.0"
ACCOUNT    = "1483053046124984"          # кабінет ad5 (Анна Олеговна)
# 09.12: Відень переїжджає з ad5 у новий кабінет ad6 (РК 8.12_Vienna_smas_ad6) — тягнемо обидва.
# ad6 живе в поясі Asia/Istanbul: денні рядки insights там на годину зсунуті проти Києва (прийнятно).
# Збій додаткового кабінету НЕ валить дашборд: його рядки пропускаються, причина — у лозі.
# 09.12: у ad6 також стомат Київ — РК 8.12_stomatologia_Kyiv (лід-форма 8.12_board_25-45_W,
# форма та сама 14.08_Kyiv_vinery_1q + квіз-ад-сет 8.12_quiz_…). Назви за тими ж правилами,
# тож картки «Стомат Київ» / «Стомат Квіз» зводять обидва кабінети без окремої логіки.
# 19.12: ad7 — квіз стомату (18.12_stomatologia_Kyiv_ad7) і Відень (19.12_Vienna_smas_ad7), показ з 20.12.
ACCOUNTS   = [ACCOUNT, "1667718068170132", "1144414661687677"]   # ad5, ad6, ad7
# З якої дати в додатковому кабінеті взагалі є дані (ad6 створено 08.12): старіші дні не питаємо,
# а періоди цілком до цієї дати (минулий місяць) для нього пропускаються.
ACC_SINCE  = {"1667718068170132": "2026-12-08", "1144414661687677": "2026-12-19"}
DAILY_FIX_MAX_DAYS = 62    # стеля поденного перезапиту (див. _fix_daily_spend)
DATE_FROM  = "2026-08-15"                # старт Ірини в цьому кабінеті
TZ         = _eu_zone("Europe/Kyiv", 2)   # Київ: літо +3 / зима +2 (фіксований +3 після 25.10 зсував добу)
TODAY      = datetime.datetime.now(TZ).date().isoformat()
DATA_FILE  = "vena/data.json"

# ---- напрямки (в термінах дашборда — «менеджери») -------------------------
# classify() іде по порядку: Відень ПЕРЕД «смас», бо «15.08_Vienna_smas» містить обидва.
LEAD_KW = {
    # Стамбул НА ПОЧАТКУ: «8.11_Istanbul_smas» містить smas і інакше впав би в «СМАС Київ».
    # Instagram-РК (ліди в Direct) — окрема картка «Инста…», ПЕРЕД лід-формами Стамбула.
    "Инста Стамбул": ("istanbul_instagram", "istanbul_direct", "стамбул_инст"),
    "Стамбул":       ("istanbul", "стамбул", "stambul"),
    # косметологія ПЕРЕД рештою: «3.09_cosmetology_USA» / «10.09_cosmetology_Ukraine».
    # США перед UA, бо запасне слово «cosmetology» в UA інакше перехопило б обидві.
    "Косметологія США": ("cosmetology_usa", "cosmetology usa"),
    "Косметологія UA":  ("cosmetology_ukraine", "cosmetology_ua", "cosmetology"),
    # Львів ПЕРЕД «Стомат Київ» (запуск стоматології Львова; назва РК має містити lviv/львів)
    "Стомат Львів": ("lviv", "lvov", "львів", "львов"),
    "Стомат Київ": ("stomatologia", "viniry", "vinir", "стомат", "quiz"),
    "Відень":      ("vienna", "wien", "відень", "вена"),
    "Тернопіль":   ("ternopil", "тернопіл"),
    # Харків ПЕРЕД «СМАС Київ»: «31.08_Kharkiv_smas» містить і kharkiv, і smas
    "СМАС Харків": ("kharkiv", "kharkov", "харків", "харьков"),
    "СМАС Київ":   ("smas", "смас"),
}
CITY_OF = {"Стомат Київ": "Київ", "Стомат Квіз": "Київ", "Відень": "Відень",
           "Тернопіль": "Тернопіль", "СМАС Київ": "Київ", "СМАС Харків": "Харків",
           "Косметологія UA": "Україна", "Косметологія США": "США",
           "Стамбул": "Стамбул", "Инста Стамбул": "Стамбул", "Стомат Львів": "Львів"}
# Instagram Direct: lead-екшну нема -> «ліди» = нові переписки, які рахує сама Meta.
MSG_ACTION = "onsite_conversion.messaging_conversation_started_7d"

# ---- Google-таблиця «Лиды Анна Олеговна» ----------------------------------
SHEET_ID = "1RdXP96bS0e6UPnPrkql4z4n21cNV7FbMuk6fdWYHnPA"
# CRM-вкладки (статуси адміна) і сирі вкладки (атрибуція лід -> ad_id) по напрямках.
# Нові напрямки (СМАС Київ / Тернопіль): допиши сюди назви вкладок, коли з'являться.
# «Стомат Квиз Ирина» — вкладка адмінів зі статусами квіз-лідів (телефони/дати
# тягнуться ARRAYFORMULA з сирої «Квіз Ирина»; саму сиру НЕ читаємо, щоб не задвоїти).
MANAGER_SHEET = {"Стомат Київ": ["Стомат Ирина"],
                 "Стомат Квіз": ["Стомат Квиз Ирина"],
                 "Відень":      ["Вена Ирина"],
                 "СМАС Київ":   ["Smas Киев"],
                 # 13.11: ботокс Тернопіль (ад-сет 5.11_..._ботокс у РК 20.08_Ternopil_smas,
                 # тож витрати й так у «Тернопіль») — його статуси в окремій вкладці.
                 "Тернопіль":   ["Smas Тернополь", "Ботокс Тернополь"],
                 # вкладки ще нема (РК стартувала 31.08) — кандидати, неіснуючі читаються м'яко
                 "СМАС Харків": ["Smas Харьков", "Smas Харків"]}
# ---- ФАКТ адміністраторів: щоденна таблиця «Отчет Анна Олеговна» -----------
# Окрема таблиця Наталії (доступ «за посиланням» -> читається без авторизації,
# через gviz). Рядок = день + напрямок; колонка «в запись всего» = скільки
# записів адмін зробив ЗА ЦЕЙ ДЕНЬ (включно зі старими лідами), тоді як наші
# «Записи» — це позначки в CRM за датою СТВОРЕННЯ ліда. Тому дві цифри законно
# різняться; факт показуємо окремим рядком на картці, як у головному дашборді.
ADMIN_SHEET = "1rulsNHGXu8mitgptrQnEeI5ZV2nt3HPCzimPnFwYys4"
ADMIN_GID   = "1811972916"          # вкладка «отчет»
ADMIN_ME    = "ирина"               # колонка «таргетолог» — беремо тільки свої рядки
# У таблиці адмінів стоматологія — ОДИН рядок «Лиды стоматология к.» на лід-форму
# і квіз разом, тому факт лягає на «Стомат Київ», а картка Квіза лишається без
# факту. factGroup каже фронту, які напрямки покриває цей один рядок.
FACT_GROUP  = {"Стомат Київ": ["Стомат Київ", "Стомат Квіз"]}

def _fact_dir(name):
    """«название инст» у таблиці адмінів -> напрямок дашборда (None = не наше)."""
    s = (name or "").strip().lower()
    # Стамбул (09.11 запущено лише Instagram Direct) — будь-який рядок, навіть «@…»
    if "стамбул" in s or "istanbul" in s or "stambul" in s:
        return "Инста Стамбул"
    if not s or s.startswith("@"):           # інстаграм-діалоги в дашборді не ведемо
        return None
    # 13.11: рядок ботоксу в звіті — «ботокс т» (Тернопіль); РК ботоксу — у Тернополі
    if re.match(r"ботокс\s*(т\b|терноп)", s): return "Тернопіль"
    if "стоматолог" in s:                    return "Стомат Київ"
    if "вена" in s or "вену" in s:           return "Відень"
    if "тернопол" in s or "тернопіл" in s:   return "Тернопіль"
    if "харьков" in s or "харків" in s:      return "СМАС Харків"
    if "смас" in s and ("киев" in s or "київ" in s): return "СМАС Київ"
    return None

def fetch_admin_fact():
    """{напрямок: {"YYYY-MM-DD": записів за день}} з таблиці адміністраторів."""
    url = ("https://docs.google.com/spreadsheets/d/%s/gviz/tq?tqx=out:json&gid=%s"
           % (ADMIN_SHEET, ADMIN_GID))
    req = urllib.request.Request(url, headers={"User-Agent": "vena-dashboard-refresh"})
    with urllib.request.urlopen(req, timeout=120) as r:
        txt = r.read().decode("utf-8", "replace")
    j = json.loads(txt[txt.index("{"): txt.rindex("}") + 1])
    daily, skipped = {}, {}
    for row in j["table"]["rows"]:
        c = row.get("c") or []
        def g(i, _c=c):
            return _c[i].get("v") if i < len(_c) and _c[i] else None
        if str(g(1) or "").strip().lower() != ADMIN_ME:
            continue
        dv = g(0)
        if not isinstance(dv, str) or not dv.startswith("Date("):
            continue          # рядки-заголовки міст і порожні
        md = re.match(r"Date\((\d+),(\d+),(\d+)", dv)
        if not md:
            continue
        d = "%s-%02d-%02d" % (md.group(1), int(md.group(2)) + 1, int(md.group(3)))
        if d < DATE_FROM:
            continue
        who = _fact_dir(g(3))
        if not who:
            nm = str(g(3) or "").strip()
            if nm: skipped[nm] = skipped.get(nm, 0) + 1
            continue
        b = int(num(g(5)))
        if b:
            daily.setdefault(who, {})
            daily[who][d] = daily[who].get(d, 0) + b
    if skipped:
        print("  факт: пропущено рядків ->", ", ".join(
            "%s x%d" % (k, v) for k, v in sorted(skipped.items())))
    return daily

RAW_SHEETS    = ["fbS", "fbV",
                 # кандидати «на виріст» — неіснуючі просто не прочитаються (м'яко)
                 "fbS2", "fbV2", "fbT", "fbK", "fbH", "fbX", "fb1", "fb2",
                 # 21.09: адмін перепідключив експорт форм після їх оновлення в Meta —
                 # ліди пішли в нові вкладки з назвою форми (+ дублі fb0/fbg/fb4/fbM).
                 # ПАМ'ЯТКА: після кожного редагування форми в Meta експорт створює нову
                 # вкладку — її треба додати сюди, інакше ад-сети/креативи без записів.
                 "20.08_Kyiv_form (v3)", "20.08_Kyiv_form (v4)", "20.08_Ternopil_form (v2)",
                 "fb0", "fbg", "fb4", "fbM", "fb3", "fb5", "fb6",
                 # 13.11: Bfb = форма ботоксу Тернопіль (5.11_Ternopil_botox_form_v2-copy),
                 # Kfb = нова форма Києва з питанням «де ви живете?»
                 "Bfb", "Kfb"]

# ---- ROAS: середній чек ----------------------------------------------------
UAH_USD = 0.0239   # ~41.8 грн/$
EUR_USD = 1.17
AVG_CHECK = {"Стомат Київ": (39990, "UAH"),
             "Стомат Квіз": (39990, "UAH"),
             "Відень":      (149,   "EUR"),
             "СМАС Київ":   (2499,  "UAH"),
             "Тернопіль":   (2499,  "UAH"),
             "СМАС Харків": (2499,  "UAH"),
             "Косметологія UA":  (999, "UAH"),
             "Косметологія США": (39,  "USD")}

def check_usd_node(m):
    v = AVG_CHECK.get(m)
    if not v:
        return None
    amt, cur = v
    rate = {"UAH": UAH_USD, "EUR": EUR_USD, "USD": 1.0}[cur]
    return {"amount": amt, "cur": cur, "usd": round(amt * rate, 2)}

STATUS_FIELDS = ["статус", "комментарий", "коментарий", "статус_", "lead_status",
                 "первый_звонок", "первое_сообщение", "второй_звонок", "второе_сообщение",
                 "третий_звонок", "третье_сообщение",
                 "статус_crm"]   # статус з KeyCRM — останнім, тож він «найсвіжіший»

def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "vena-dashboard-refresh"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.load(r)

def num(x):
    try: return float(x)
    except (TypeError, ValueError): return 0.0

def phone9(p):
    d = "".join(c for c in str(p or "") if c.isdigit())
    return d[-9:] if len(d) >= 9 else ""

def _phone_of(r):
    for k in ("phone_number", "phone", "telefonnummer", "номер_телефона", "номер_телефону"):
        if r.get(k):
            return r[k]
    return ""

def _strip_id_prefix(v):
    s = str(v or "").strip()
    if len(s) > 1 and ":" in s[:4]:
        s = s.split(":", 1)[1]
    return s.strip()

def rate_metrics(imp, clicks, spend, reach):
    return {"ctr":  round(clicks / imp * 100, 2) if imp else None,
            "cpm":  round(spend / imp * 1000, 2) if imp else None,
            "freq": round(imp / reach, 2)        if reach else None,
            "impr": int(imp), "clicks": int(clicks)}

def daterange(start, end):
    s = datetime.date.fromisoformat(start); e = datetime.date.fromisoformat(end)
    out = []; d = s
    while d <= e:
        out.append(d.isoformat()); d += datetime.timedelta(days=1)
    return out

# ---------------- META (Graph API напряму; без Windsor) ----------------
def graph_rows(fields, dfrom, dto):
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
    for acc in ACCOUNTS:
        a_from = max(dfrom, ACC_SINCE.get(acc, dfrom))
        if a_from > dto:
            continue                       # кабінету в цьому періоді ще не було
        p = dict(params, time_range=json.dumps({"since": a_from, "until": dto}))
        try:
            got = _graph_rows_acc(acc, p, daily)
            if daily and acc != ACCOUNT:
                got = _fix_daily_spend(acc, p, got, a_from, dto)
            out += got
        except Exception as e:
            if acc == ACCOUNT:
                raise
            print("  meta act_%s FAIL (кабінет пропущено):" % acc, str(e)[:300])
    return out

def _graph_rows_acc(acc, params, daily):
    url = "%s/act_%s/insights?%s" % (GRAPH_API, acc, urllib.parse.urlencode(params))
    out = []
    while url:
        try:
            payload = http_json(url)
        except urllib.error.HTTPError as e:
            body = ""
            try: body = e.read().decode("utf-8", "replace")[:300]
            except Exception: pass
            raise RuntimeError("graph HTTP %s: %s" % (e.code, body))
        for r in payload.get("data", []):
            leads = 0
            want = MSG_ACTION if str(classify(r.get("campaign_name"))[1] or "").startswith("Инста") else "lead"
            for a in (r.get("actions") or []):
                if a.get("action_type") == want:
                    leads += int(float(a.get("value") or 0))
            row = {"campaign": r.get("campaign_name"), "spend": r.get("spend"),
                   "impressions": r.get("impressions"), "clicks": r.get("clicks"),
                   "reach": r.get("reach"), "actions_lead": leads,
                   "adset_id": r.get("adset_id"), "adset_name": r.get("adset_name"),
                   "ad_id": r.get("ad_id"), "ad_name": r.get("ad_name")}
            if daily:
                row["date"] = r.get("date_start")
            out.append(row)
        url = (payload.get("paging") or {}).get("next")
    return out

def _fix_daily_spend(acc, params, rows, dfrom, dto):
    """Граблі Meta (21.10, кабінет 1 і НВ): insights з time_increment=1 на діапазон від 2 днів
    інколи віддає spend=0 при правильних лідах; один день або запит без розбивки — правильні.
    ad5 не зачеплений, ad6 — новий і неперевірений, тож для додаткових кабінетів звіряємо суму
    поденних витрат з одним запитом без розбивки. Розбіжність -> перезапит кожного дня окремо
    (останні DAILY_FIX_MAX_DAYS днів; старші лишаються як є)."""
    if dfrom >= dto:
        return rows                        # один день — бага немає
    p_tot = {k: v for k, v in params.items() if k != "time_increment"}
    tot = sum(num(r.get("spend")) for r in _graph_rows_acc(acc, p_tot, False))
    day_sum = sum(num(r.get("spend")) for r in rows)
    if abs(tot - day_sum) <= max(0.05, tot * 0.01):
        return rows
    days = daterange(dfrom, dto)[-DAILY_FIX_MAX_DAYS:]
    print("  meta act_%s: поденно $%.2f, разом $%.2f (баг time_increment=1) -> перезапит по днях: %d"
          % (acc, day_sum, tot, len(days)))
    fixed = [r for r in rows if str(r.get("date") or "") < days[0]]
    for d in days:
        fixed += _graph_rows_acc(acc, dict(params, time_range=json.dumps({"since": d, "until": d})), True)
    return fixed

def meta_rows(fields, dfrom, dto):
    if not META_TOKEN:
        raise RuntimeError("META_TOKEN не заданий")
    return graph_rows(fields, dfrom, dto)

def classify(campaign):
    cl = str(campaign or "").lower()
    if not cl:
        return (None, None)
    for m, kws in LEAD_KW.items():
        if any(k in cl for k in kws):
            return ("lead", m)
    return (None, None)

# Ліміт лідів плану ADSQuiz: 17.09.2026 13:20 Київ лічильник «Your plan» показував 35.
# Рахуємо квіз-ліди з листа «Квіз Ирина» після цього моменту -> залишок; алерт при <=3
# (дашборд + вечірній бриф) = сигнал переставити квіз-оголошення на viniry-kyiv.github.io.
ADSQUIZ_PLAN = {"base_at": "2026-09-17T13:20:00", "base_left": 35}

def _is_quiz_adset(adset):
    a = str(adset or "").lower()
    return "quiz" in a or "квіз" in a or "квиз" in a

def _is_kyiv_quiz(campaign, adset):
    """Квіз-адсет САМЕ київської стоматології. Перевірка кампанії обов'язкова:
    інакше будь-який адсет зі словом «quiz» (напр. 4.09_Miami_quiz у РК
    3.09_cosmetology_USA) падав у картку «Стомат Квіз» і перетягував на себе
    київські квіз-записи."""
    return _is_quiz_adset(adset) and classify(campaign)[1] == "Стомат Київ"

def classify_row(campaign, adset=None):
    """Квіз — окрема картка: адсет із «quiz» у назві в РК київської стоматології
    йде в «Стомат Квіз», решта — по назві кампанії, як раніше."""
    if _is_kyiv_quiz(campaign, adset):
        return ("lead", "Стомат Квіз")
    return classify(campaign)

def _name_date(name):
    """Датний префікс «dd.mm_» у назві адсета/оголошення -> 'mm-dd' (порівнюване в межах року)."""
    mt = re.match(r"\s*(\d{1,2})\.(\d{1,2})[._ ]", str(name or ""))
    return "%02d-%02d" % (int(mt.group(2)), int(mt.group(1))) if mt else None

def _pick_by_date(cands, name_of, cd):
    """Коли квіз-адсетів/оголошень кілька (старий вимкнений + новий), а UTM назву не дала:
    беремо той, що вже існував на дату ліда — найпізніший датний префікс назви <= дати ліда."""
    md = cd[5:10] if cd and len(cd) >= 10 else ""
    best, bd = None, ""
    for aid in cands:
        d = _name_date(name_of(aid))
        if d and md and d <= md and d > bd:
            best, bd = aid, d
    return best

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
    """Денні spend/leads по кампаніях. None = Meta недоступна (старі дані лишаються)."""
    try:
        # рівень adset, щоб квіз-адсет виділявся в окрему картку «Стомат Квіз»
        rows = graph_rows(["date", "campaign", "adset_id", "adset_name",
                           "spend", "actions_lead"], DATE_FROM, TODAY)
        print("meta: GRAPH API | rows:", len(rows))
        return rows
    except Exception as e:
        print("meta FAIL (перевір, що META_TOKEN бачить act_%s):" % ACCOUNT, str(e)[:300])
        return None

_ACC_LIVE = {}

def _acc_live(acc):
    """False, якщо кабінет не крутить рекламу (борг, вимкнено): його ад-сети Meta
    все одно віддає як ACTIVE. 1 = активний, 9 = пільговий період (ще крутиться)."""
    if acc not in _ACC_LIVE:
        try:
            q = urllib.parse.urlencode({"fields": "account_status", "access_token": META_TOKEN})
            st = int(http_json("%s/act_%s?%s" % (GRAPH_API, acc, q)).get("account_status") or 1)
            _ACC_LIVE[acc] = st in (1, 9)
            if not _ACC_LIVE[acc]:
                print("  act_%s: account_status=%s, реклама стоїть -> не показую як активну" % (acc, st))
        except Exception as e:
            print("  account_status act_%s FAIL (вважаю активним):" % acc, str(e)[:120])
            _ACC_LIVE[acc] = True
    return _ACC_LIVE[acc]

def _graph_all(edge, fields, extra=None, live_only=False):
    params = {"fields": fields, "limit": "200", "access_token": META_TOKEN}
    if extra:
        params.update(extra)
    out = []
    for acc in ACCOUNTS:
        if live_only and not _acc_live(acc):
            continue
        url = "%s/act_%s/%s?%s" % (GRAPH_API, acc, edge, urllib.parse.urlencode(params))
        got = []
        try:
            while url:
                payload = http_json(url)
                got += payload.get("data", [])
                url = (payload.get("paging") or {}).get("next")
        except Exception as e:
            if acc == ACCOUNT:
                raise
            print("  %s act_%s FAIL (кабінет пропущено):" % (edge, acc), str(e)[:200])
            continue
        out += got
    return out

# ---------------- Google-таблиця через міст ----------------
_SHEET_CACHE = {}

def _norm_header(h):
    return str(h).strip().lower().replace(" ", "_")

def fetch_sheet_rows(sheet):
    ck = (SHEET_ID, sheet)
    if ck in _SHEET_CACHE:
        return _SHEET_CACHE[ck]
    if not SHEETS_URL or not SHEETS_KEY:
        raise RuntimeError("SHEETS_URL / SHEETS_KEY не задані")
    url = "%s?key=%s&ss=%s&sheet=%s" % (SHEETS_URL, urllib.parse.quote(SHEETS_KEY),
                                        SHEET_ID, urllib.parse.quote(sheet))
    payload = None; last_err = None
    for _att in range(3):
        try:
            payload = http_json(url); break
        except urllib.error.HTTPError as e:
            body = ""
            try: body = e.read().decode("utf-8", "replace")[:300]
            except Exception: pass
            last_err = RuntimeError("HTTP %s: %s" % (e.code, body))
        except Exception as e:
            last_err = e
        time.sleep(4)
    if payload is None:
        raise last_err
    if isinstance(payload, dict) and payload.get("error"):
        raise RuntimeError("bridge: %s" % payload["error"])
    headers = [_norm_header(h) for h in (payload.get("headers") or [])]
    rows = []
    for raw in (payload.get("rows") or []):
        d = {}
        for i, h in enumerate(headers):
            if h and i < len(raw):
                if h in d and str(raw[i] or "").strip() == "":
                    continue
                d[h] = raw[i]
        rows.append(d)
    _SHEET_CACHE[ck] = rows
    return rows

# ---------------- записи ----------------
def _book_date_cell(r):
    for k, v in r.items():
        if "дата_и_время_записи" in str(k) or "дата_і_час_запису" in str(k):
            s = str(v or "").strip()
            if s not in ("", "0", "-", "—", "None"):
                return s
    return ""

def is_booked(r):
    # Правило Ірини (21.08): запис = заповнена «дата_и_время_записи» АБО слово
    # «запис» у колонці «статус». Коментарі/касания НЕ рахуємо — там «записалася
    # до знайомих», «запишеться після відпустки» тощо давали завищення.
    if _book_date_cell(r):
        return True
    for sf in ("статус", "статус_", "lead_status", "статус_crm"):
        s = str(r.get(sf) or "").lower()
        if "отказ" in s or "відмов" in s:
            continue
        for n in ("не запис", "без запис", "уже запис"):
            s = s.replace(n, "")
        if "запис" in s:
            return True
    return False

BAD_KW    = ["не из киев", "не з киев", "не з києв", "не из город", "не то место",
             "случайно", "номер не существует", "нет ватсап", "нет whatsapp",
             "повтор номера", "не из вены", "не з відня", "другой город", "інше місто",
             # статуси KeyCRM
             "з іншого міста", "номера не існує", "протипоказ"]
NORESP_KW = ["не прочитано", "игнор", "ігнор", "не взял", "не взяла", "не отвеч", "не відповід",
             "не вышел в диалог", "не вышла в диалог", "недозвон"]

def _statuses(r):
    return " | ".join(str(r.get(sf) or "") for sf in STATUS_FIELDS).lower()

def _last_status(r):
    vals = [str(r.get(sf) or "").strip() for sf in STATUS_FIELDS]
    vals = [v for v in vals if v and v not in ("0", "-", "—")]
    return vals[-1].lower() if vals else ""

def is_bad(r):
    s = _statuses(r); return any(k in s for k in BAD_KW)

def is_noresp(r):
    s = _last_status(r); return any(k in s for k in NORESP_KW)

# Усі привʼязки телефону до реклами: phone9 -> [{m, ct, ad_id, ...}, …] (сирі вкладки, квіз, KeyCRM).
# raw_idx тримає лише останню, а людина може прийти кілька разів з різної реклами.
AD_LINKS = {}

def fetch_raw_index():
    """Сирі вкладки (fbS/fbV/...) -> phone9: {m, ct, ad_id, adset_id, ad, adset}.
    Використовується і для атрибуції ад-сетів/креативів, і щоб датувати рядки
    CRM-вкладок (у них може не бути created_time). Тільки кампанії з classify()."""
    idx, stats = {}, {}
    for name in RAW_SHEETS:
        try:
            rows = fetch_sheet_rows(name)
        except Exception as e:
            print("  сира вкладка", name, "->", str(e)[:60]); continue
        n = 0; last = ""
        for r in rows:
            ph = phone9(_phone_of(r))
            if not ph:
                continue
            ct = str(r.get("created_time") or "")[:10]
            if ct and ct > last:
                last = ct
            _k, m = classify(r.get("campaign_name"))
            ad_id = _strip_id_prefix(r.get("ad_id"))
            as_id = _strip_id_prefix(r.get("adset_id"))
            cur = idx.get(ph)
            h = {"m": m, "ct": ct, "ad_id": ad_id, "adset_id": as_id,
                 "ad": str(r.get("ad_name") or ""),
                 "adset": str(r.get("adset_name") or "")}
            AD_LINKS.setdefault(ph, []).append(h)
            if cur is None or (ct and ct > cur.get("ct", "")):
                idx[ph] = h
            n += 1
        stats[name] = {"rows": n, "last_lead": last}
        print("  сира вкладка %-6s -> %d лідів (останній %s)" % (name, n, last or "?"))
    # Квіз-ліди (вебхук ADSQuiz -> лист «Квіз Ирина»): ad_id немає, атрибуція по
    # НАЗВАХ з UTM (utm_term = ад-сет, utm_content = оголошення). build_adsets/
    # build_creatives підставлять id по назві з інсайтів Meta.
    try:
        rows = fetch_sheet_rows("Квіз Ирина")
        n = 0; last = ""; since = 0
        for r in rows:
            ctf = str(r.get("created_time") or "")
            # заявки з власного квіза viniry-kyiv.github.io (raw містить "quiz-site") не
            # витрачають ліміт ADSQuiz — не рахуємо їх у залишок
            if ctf and ctf[:19] >= ADSQUIZ_PLAN["base_at"] and "quiz-site" not in str(r.get("raw") or ""):
                since += 1
            ph = phone9(_phone_of(r))
            if not ph:
                continue
            ct = ctf[:10]
            if ct and ct > last:
                last = ct
            cur = idx.get(ph)
            h = {"m": "Стомат Квіз", "ct": ct, "ad_id": "", "adset_id": "",
                 "ad": str(r.get("utm_content") or ""),
                 "adset": str(r.get("utm_term") or ""), "quiz": True}
            AD_LINKS.setdefault(ph, []).append(h)
            if cur is None or (ct and ct > cur.get("ct", "")):
                idx[ph] = h
            n += 1
        stats["Квіз Ирина"] = {"rows": n, "last_lead": last, "since_base": since}
        print("  квіз-вкладка       -> %d лідів (останній %s)" % (n, last or "?"))
    except Exception as e:
        print("  квіз-вкладка ->", str(e)[:60])
    return idx, stats

def _book_kind(r):
    """Тип запису зі статусу: «Запись консультация» -> kons, «Запись установка» -> inst.
    Викликається лише для лідів, що вже пройшли is_booked(). Запис без типу -> None
    (рахується в записах загалом, але не в розбивці)."""
    if r.get("тип_crm"):
        return r["тип_crm"]              # поле «Тип запису» у картці KeyCRM
    for sf in ("статус", "статус_", "lead_status"):
        s = str(r.get(sf) or "").lower()
        if "запис" not in s:
            continue
        if "установ" in s:
            return "inst"
        if "конс" in s:
            return "kons"
    return None

def _kc_get(path):
    req = urllib.request.Request(KEYCRM_API + path, headers={
        "Authorization": "Bearer " + KEYCRM_KEY, "Accept": "application/json",
        "User-Agent": "vena-dashboard-refresh"})
    last = None
    for _att in range(3):
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            last = RuntimeError("KeyCRM HTTP %s" % e.code)
            if e.code == 429:            # ліміт API ~60 запитів/хв
                time.sleep(20); continue
            if e.code in (401, 403):
                raise last
        except Exception as e:
            last = e
        time.sleep(3)
    raise last

def _kyiv_iso(ts):
    try:
        d = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00").replace(".000000", ""))
        return d.astimezone(TZ).replace(microsecond=0).isoformat()
    except Exception:
        return str(ts or "")[:19]

def card_manager(c):
    """Картка KeyCRM -> напрямок дашборда (None = не наша воронка)."""
    m = KEYCRM_PIPE.get(c.get("pipeline_id"))
    if m == "Стомат Київ" and (str(c.get("utm_source") or "") == "quiz"
                               or str(c.get("title") or "").lower().startswith("квіз")):
        return "Стомат Квіз"
    if m == "Стамбул" and not c.get("utm_campaign"):
        return "Инста Стамбул"           # картка з переписки в Direct (без реклами-форми)
    return m

def card_phone(c):
    for cand in re.findall(r"\+?\d[\d\s\-()]{8,}\d", json.dumps(c.get("contact") or {})):
        ph = phone9(cand)
        if ph:
            return ph
    return ""

def card_status(c):
    st = c.get("status") or {}
    if str(st.get("alias") or "") == "successful":
        return "запис (прийшов)"          # «Прийшов» = записався і прийшов
    return str(st.get("title") or "").strip().lower()

def card_kind(c):
    """Поле картки KeyCRM «Тип запису» (список: Консультація / Установка) -> kons | inst | "".
    Стрічку коментарів картки API не віддає, тому тип беремо лише з поля."""
    for f in c.get("custom_fields") or []:
        if not re.match(r"\s*тип\s+запис", str(f.get("name") or "").lower()):
            continue
        v = json.dumps(f.get("value"), ensure_ascii=False).lower()
        kons, inst = "консульт" in v, "установ" in v or "встановл" in v
        if kons != inst:
            return "inst" if inst else "kons"
    return ""

CARD_UTM = ("utm_campaign", "utm_term", "utm_content", "utm_source")

def fold_chat_cards(cards):
    """Одна людина = одна картка. Адмін інколи створює з переписки ще й картку «Чат з …»
    (без utm) — буває, в чужій воронці: 17.12 клієнтка з форми Відня отримала другу картку
    «Запис» у Тернополі, і ад-сет Відня показав 1 лід і 2 записи. Картку без utm, у якої за
    тим самим телефоном є картка з форми/квіза (створена від 7 днів раніше до 2 днів пізніше),
    не рахуємо: лід і запис лишаються в напрямку форми. Запис, поставлений лише на ручній
    картці, переноситься на картку форми. Картки з utm не згортаються ніколи: це окремі заявки.
    -> (картки без дублів, {id картки форми: статус запису}, скільки згорнуто)"""
    def _day(c):
        try:
            return datetime.date.fromisoformat(_kyiv_iso(c.get("created_at"))[:10])
        except Exception:
            return None
    forms = {}
    for c in cards:
        if any(c.get(k) for k in CARD_UTM) and card_manager(c):
            ph = card_phone(c)
            if ph and _day(c):
                forms.setdefault(ph, []).append(c)
    keep, moved, folded = [], {}, 0
    kinds = {}
    for c in cards:
        best = None
        if not any(c.get(k) for k in CARD_UTM) and card_manager(c):
            d = _day(c)
            near = [(abs((d - _day(f)).days), i, f)
                    for i, f in enumerate(forms.get(card_phone(c)) or [])
                    if d and -2 <= (d - _day(f)).days <= 7]
            best = min(near)[2] if near else None
        if best is None:
            keep.append(c)
            continue
        folded += 1
        st = card_status(c)
        if is_booked({"статус_crm": st}) and not is_booked({"статус_crm": card_status(best)}):
            moved[best.get("id")] = st
        if card_kind(c):
            kinds[best.get("id")] = card_kind(c)
    for f in keep:                       # тип, поставлений лише на ручній картці
        f["_kind"] = card_kind(f) or kinds.get(f.get("id")) or ""
    return keep, moved, folded

def fetch_keycrm():
    """Картки KeyCRM з KEYCRM_SINCE -> ({напрямок: [рядки як у CRM-вкладці]}, {phone9: hit}, stats).
    None, якщо ключа немає. Виняток = KeyCRM недоступний (записи тоді лишаються з минулого запуску)."""
    if not KEYCRM_KEY:
        return None, {}, {}
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    flt = urllib.parse.quote("%s, %s" % (KEYCRM_SINCE, now))
    cards, page = [], 1
    while page <= 200:
        p = _kc_get("/pipelines/cards?limit=50&page=%d&include=contact.client,status,custom_fields"
                    "&filter%%5Bcreated_between%%5D=%s" % (page, flt))
        d = p.get("data") or []
        cards += d
        if not p.get("next_page_url") or not d:
            break
        page += 1
        time.sleep(1.1)
    cards, moved, folded = fold_chat_cards(cards)
    if folded:
        print("  KeyCRM: ручних карток-дублів згорнуто %d (записів перенесено на картку форми: %d)"
              % (folded, len(moved)))
    rows_by, hits, stats = {}, {}, {}
    for c in cards:
        m = card_manager(c)
        st = moved.get(c.get("id")) or card_status(c)
        ph = card_phone(c)
        if m == "Инста Стамбул" and not ph and c.get("id"):
            # картка з переписки Direct («Чат з …») телефону не має — рахуємо її за id картки
            # (30.11: 4 записи Стамбула в KeyCRM, на дашборді 0, бо картки без телефону відкидались)
            ph = "kc%s" % c["id"]
        if not m or not ph:
            continue
        ct = _kyiv_iso(c.get("created_at"))
        rows_by.setdefault(m, []).append({"created_time": ct, "phone_number": ph,
                                          "статус_crm": st, "_crm": True,
                                          "тип_crm": c.get("_kind") or ""})
        cur_h = hits.get(ph)
        h = {"m": m, "ct": ct[:10], "ad_id": "", "adset_id": "",
             "ad": str(c.get("utm_content") or ""), "adset": str(c.get("utm_term") or ""),
             "campaign": str(c.get("utm_campaign") or ""),
             "quiz": m == "Стомат Квіз", "byname": bool(c.get("utm_term"))}
        AD_LINKS.setdefault(ph, []).append(h)
        if cur_h is None or ct[:10] > cur_h.get("ct", ""):
            hits[ph] = h
        s = stats.setdefault(m, {"cards": 0, "booked": 0, "last": ""})
        s["cards"] += 1
        if is_booked({"статус_crm": st}):
            s["booked"] += 1
        if ct > s["last"]:
            s["last"] = ct[:16]
    print("  KeyCRM: %d карток | %s" % (len(cards), ", ".join(
        "%s %d/%d" % (k, v["booked"], v["cards"]) for k, v in sorted(stats.items()))))
    return rows_by, hits, stats

def merge_crm(rows, crm_rows):
    """Рядки Google-вкладки + картки KeyCRM. Той самий телефон (і дата ±2 дні або дати в
    таблиці немає) = один лід: статус KeyCRM дописується в рядок таблиці. Решта карток
    (нові ліди без рядка в таблиці, Direct, Стамбул) додаються окремими рядками."""
    by_ph = {}
    for r in rows:
        ph = phone9(_phone_of(r))
        if ph:
            by_ph.setdefault(ph, []).append(r)
    extra = []
    for c in crm_rows:
        best = None
        try:
            cd = datetime.date.fromisoformat(c["created_time"][:10])
        except Exception:
            cd = None
        for r in by_ph.get(c["phone_number"], []):
            if r.get("_crm_merged"):
                continue
            rd = str(r.get("created_time") or "")[:10]
            if not re.match(r"\d{4}-\d{2}-\d{2}$", rd):
                best = best or r
                continue
            if cd and abs((datetime.date.fromisoformat(rd) - cd).days) <= 2:
                best = r
                break
        if best is not None:
            best["статус_crm"] = c["статус_crm"]
            best["_crm_merged"] = True
            if c.get("тип_crm"):
                best["тип_crm"] = c["тип_crm"]
        else:
            extra.append(c)
    return list(rows) + extra

def _tally_manager(rows, today, raw_idx):
    """Метрики однієї CRM-вкладки. Лід Ірини = created_time >= DATE_FROM
    (з рядка або з сирої вкладки по телефону).
    Якщо дати немає ніде — беремо дату СУСІДНЬОГО рядка: вкладка заповнюється
    хронологічно, а порожня created_time означає збій ARRAYFORMULA (лід не
    доїхав у сиру вкладку Meta). Без цього такі рядки просто зникали зі звіту
    разом із записами. Відсічення < DATE_FROM лишається, тож ліди попереднього
    таргетолога все одно не потраплять."""
    dates = []
    for r in rows:
        ct = str(r.get("created_time") or "")[:10]
        if not re.match(r"\d{4}-\d{2}-\d{2}", ct):
            ph0 = phone9(_phone_of(r))
            ct = ((raw_idx.get(ph0) or {}).get("ct") or "") if ph0 else ""
        dates.append(ct if re.match(r"\d{4}-\d{2}-\d{2}", ct or "") else "")
    filled, last = list(dates), ""
    for i, d in enumerate(dates):          # дата попереднього рядка з датою
        if d: last = d
        elif last: filled[i] = last
    nxt = ""
    for i in range(len(dates) - 1, -1, -1):  # для рядків над найпершою датою
        if dates[i]: nxt = dates[i]
        elif not filled[i] and nxt: filled[i] = nxt
    guessed = sum(1 for i, d in enumerate(dates) if not d and filled[i])
    if guessed:
        print("  дата з сусіднього рядка для %d рядків без created_time" % guessed)
    seen = {}
    for i, r in enumerate(rows):
        ph = phone9(_phone_of(r))
        if not ph and r.get("_crm") and str(r.get("phone_number") or "").startswith("kc"):
            ph = r["phone_number"]           # Direct-картка KeyCRM без телефону (ключ = id картки)
        if not ph:
            continue
        seen[(ph, filled[i])] = (r, filled[i])
    yest = today - datetime.timedelta(days=1)
    # періоди — лише ЗАКРИТІ дні (Ірина, 18.10): 3/7 днів до вчора, місяць = місяць учорашнього дня
    month_start = yest.replace(day=1)
    pm_start = (month_start - datetime.timedelta(days=1)).replace(day=1)
    booked = b7 = b1 = leads = 0
    bY = bM = bPM = b3 = 0
    old_keys, booked_keys = [], []
    _PK = ("yest", "d3", "d7", "month", "pmonth", "all")     # d3 — з 08.10 (прохання Ірини)
    Q = {p: {"leads": 0, "bad": 0, "noresp": 0} for p in _PK}
    K = {p: 0 for p in _PK}   # записи на консультацію
    I = {p: 0 for p in _PK}   # записи на установку
    leadsQ = []
    for (ph, ct), (r, _) in seen.items():
        if not ct or ct < DATE_FROM:
            continue                     # лід до 15.08 = попередній таргетолог
        leads += 1
        try:
            cd = datetime.date.fromisoformat(ct)
        except Exception:
            cd = None
        bk = is_booked(r)
        bd = (not bk) and is_bad(r)
        nr = (not bk) and (not bd) and is_noresp(r)
        buckets = ["all"]
        if cd:
            if cd == yest: buckets.append("yest")
            if 1 <= (today - cd).days <= 3: buckets.append("d3")
            if 1 <= (today - cd).days <= 7: buckets.append("d7")
            if month_start <= cd <= yest: buckets.append("month")
            if pm_start <= cd < month_start: buckets.append("pmonth")
        bkind = _book_kind(r) if bk else None
        for p in buckets:
            Q[p]["leads"] += 1
            if bd: Q[p]["bad"] += 1
            if nr: Q[p]["noresp"] += 1
            if bkind == "kons": K[p] += 1
            elif bkind == "inst": I[p] += 1
        leadsQ.append({"ph": ph, "cd": cd.isoformat() if cd else "", "bk": bk, "bad": bd, "nr": nr})
        if bk:
            booked += 1
            booked_keys.append("%s|%s" % (ph, ct))
            if cd:
                if 1 <= (today - cd).days <= 7: b7 += 1
                if 1 <= (today - cd).days <= 3: b3 += 1
                if cd == yest: bY += 1
                if month_start <= cd <= yest: bM += 1
                if pm_start <= cd < month_start: bPM += 1
                if cd == today:
                    b1 += 1
                else:
                    old_keys.append("%s|%s" % (ph, ct))
            else:
                old_keys.append("%s|%s" % (ph, ct))
    return {"bookings": booked, "bookings7d": b7, "bookings3d": b3, "bookings1d": b1,
            "bookingsYest": bY, "bookingsMonth": bM, "bookingsPrevMonth": bPM,
            "leads_seen": leads, "old_keys": old_keys, "q": Q,
            "kons": K, "inst": I,
            "leadsQ": leadsQ, "booked_keys": booked_keys}

def compute_bookings(raw_idx, crm_rows=None):
    today = datetime.date.fromisoformat(TODAY)
    res = {}
    crm_rows = crm_rows or {}
    for mgr in list(MANAGER_SHEET) + [m for m in crm_rows if m not in MANAGER_SHEET]:
        sheets = MANAGER_SHEET.get(mgr) or []
        rows = []
        for sheet in ([sheets] if isinstance(sheets, str) else sheets):
            try:
                rows += fetch_sheet_rows(sheet)
            except Exception as e:
                print("  CRM-вкладка FAIL", mgr, sheet, "->", str(e)[:80])
        if crm_rows.get(mgr):
            n0 = len(rows)
            rows = merge_crm(rows, crm_rows[mgr])
            print("  KeyCRM -> %-13s карток %d, нових рядків %d (решта злиті з таблицею)"
                  % (mgr, len(crm_rows[mgr]), len(rows) - n0))
        if not rows:
            continue
        res[mgr] = _tally_manager(rows, today, raw_idx)
        v = res[mgr]
        print("  CRM %-12s лідів(з 15.08) %-4d | записів %-3d 7д %-3d вчора %d"
              % (mgr, v["leads_seen"], v["bookings"], v["bookings7d"], v["bookingsYest"]))
    return res or None

def _in_period(cd, dfrom, dto):
    return bool(cd) and dfrom <= cd <= dto

def _days_apart(a, b):
    try:
        return abs((datetime.date.fromisoformat(a[:10]) - datetime.date.fromisoformat(b[:10])).days)
    except Exception:
        return None

def nearest_link(ph, m, cd):
    """Привʼязка до реклами саме цієї заявки: той самий напрямок, дата ±2 дні;
    перевага — та, що має ad_id (сира вкладка Meta), далі найближча. None = такої немає."""
    best, key = None, None
    for h in AD_LINKS.get(ph, []):
        if h.get("m") != m or not (h.get("ad_id") or h.get("adset_id") or h.get("quiz") or h.get("byname")):
            continue
        gap = _days_apart(cd, h.get("ct") or "")
        if gap is None or gap > 2:
            continue
        k = (gap > 1, not h.get("ad_id"), not h.get("adset"), gap)   # ±1 доба = різні пояси джерел
        if key is None or k < key:
            best, key = h, k
    return best

def attributed_leads(bk, raw_map):
    """Ліди для таблиць ад-сетів і креативів: [(лід, привʼязка до оголошення)].
    Оголошення шукаємо за телефоном, а той самий телефон буває в кількох напрямках (лід-форма
    + квіз, картка в чужій воронці) — тоді одне оголошення отримувало одну людину двічі.
    Тут людина рахується раз: береться лід напрямку, з якого прийшла реклама; збіг з іншого
    напрямку (±2 дні) лише додає позначку запису. Лід, що є тільки в іншому напрямку
    (картку перенесли), лишається.
    Кілька заявок однієї людини в різні дні = кожна йде до СВОЄЇ реклами (nearest_link). 18.12:
    людина пройшла квіз 05.12, а 18.12 записалась через лід-форму — і новий квіз-ад-сет
    показав чужий лід і чужий запис, бо на телефон була одна привʼязка без перевірки дати."""
    by_ph = {}
    for mgr in (bk or {}):
        for L in (bk.get(mgr, {}) or {}).get("leadsQ", []):
            if L.get("cd") and raw_map.get(L["ph"]):
                by_ph.setdefault(L["ph"], []).append((mgr, L))
    out = []
    for ph, items in by_ph.items():
        hit = raw_map[ph]
        own = [dict(L) for m, L in items if m == hit.get("m")]
        link = {id(o): nearest_link(ph, hit.get("m"), o["cd"]) or hit for o in own}
        moved = not own                    # свого ліда немає -> картку могли перенести в іншу воронку
        for m, L in items:
            if m == hit.get("m"):
                continue
            d = datetime.date.fromisoformat(L["cd"])
            twin = next((o for o in own if o.get("_m") != m
                         and abs((datetime.date.fromisoformat(o["cd"]) - d).days) <= 2), None)
            if twin is not None:
                if L["bk"] and not twin["bk"]:
                    twin.update(bk=True, bad=False, nr=False)
                continue
            h = nearest_link(ph, m, L["cd"])
            if h is None and moved and (_days_apart(L["cd"], hit.get("ct") or "") or 0) <= 7:
                h = hit
            if h is not None:
                o = dict(L, _m=m)
                own.append(o); link[id(o)] = h
        out += [(o, link[id(o)]) for o in own]
    return out

# ---------------- ад-сети / креативи по періодах ----------------
def build_adsets(periods, bk, raw_map):
    liveA = ({str(x.get("id")) for x in _graph_all("adsets", "id,effective_status", live_only=True)
              if x.get("effective_status") == "ACTIVE"} if META_TOKEN else None)
    out = {}
    for key, (dfrom, dto) in periods.items():
        try:
            rows = meta_rows(["campaign", "adset_id", "adset_name", "spend",
                              "impressions", "clicks", "reach", "actions_lead"], dfrom, dto)
        except Exception as e:
            print("  ад-сети period FAIL", key, "->", e); continue
        agg = {}
        for r in rows:
            kind, m = classify_row(r.get("campaign"), r.get("adset_name"))
            if m is None: continue
            aid = str(r.get("adset_id") or "")
            if not aid: continue
            a = agg.setdefault(aid, {"m": m, "campaign": r.get("campaign"),
                                     "adset": r.get("adset_name"), "spend": 0.0, "leads": 0,
                                     "imp": 0.0, "clicks": 0.0, "reach": 0.0})
            if r.get("adset_name"): a["adset"] = r.get("adset_name")
            a["spend"] += num(r.get("spend")); a["leads"] += int(num(r.get("actions_lead")))
            a["imp"] += num(r.get("impressions")); a["clicks"] += num(r.get("clicks"))
            a["reach"] += num(r.get("reach"))
        # квіз-ліди без adset_id: спершу по назві адсета з UTM (utm_term), далі —
        # єдиний квіз-адсет, а якщо їх кілька (старий вимкнений + новий) — по даті
        # ліда проти датного префікса назви (18.08_... / 31.08_...)
        quiz_ids = {a_id: str(a_.get("adset") or "") for a_id, a_ in agg.items()
                    if _is_kyiv_quiz(a_.get("campaign"), a_.get("adset"))}
        def _quiz_adset(hit, cd):
            want = str(hit.get("adset") or "").strip().lower()
            if want:
                for a_id, nm in quiz_ids.items():
                    if nm.strip().lower() == want:
                        return a_id
                # utm_term не оновили після перейменування ад-сета (ad6: utm_term
                # 8.12_quiz_adv_right_bank…, ад-сет 8.12_quiz_NY_right_bank…) -> єдиний
                # квіз-ад-сет з тим самим датним префіксом «dd.mm_»
                wd = _name_date(want)
                same = [a_id for a_id, nm in quiz_ids.items() if wd and _name_date(nm) == wd]
                if len(same) == 1:
                    return same[0]
            if len(quiz_ids) == 1:
                return next(iter(quiz_ids))
            return _pick_by_date(list(quiz_ids), lambda a: quiz_ids[a], cd)
        def _byname_adset(hit):
            # картки KeyCRM без ad_id: ад-сет за назвою (utm_term), при дублях — ще й за кампанією
            want = str(hit.get("adset") or "").strip().lower()
            if not want:
                return ""
            c = [a_id for a_id, a_ in agg.items() if str(a_.get("adset") or "").strip().lower() == want]
            camp = str(hit.get("campaign") or "").strip().lower()
            if len(c) > 1 and camp:
                c = [a_id for a_id in c if str(agg[a_id].get("campaign") or "").strip().lower() == camp] or c
            return c[0] if c else ""
        qmap = {}
        for L, hit in attributed_leads(bk, raw_map):
            if not _in_period(L["cd"], dfrom, dto):
                continue
            aid_h = hit["adset_id"] or (_quiz_adset(hit, L["cd"]) if hit.get("quiz") else
                                        (_byname_adset(hit) if hit.get("byname") else ""))
            if not aid_h:
                continue
            q = qmap.setdefault(aid_h, {"leads": 0, "bad": 0, "noresp": 0, "book": 0})
            q["leads"] += 1
            if L["bad"]: q["bad"] += 1
            if L["nr"]:  q["noresp"] += 1
            if L["bk"]:  q["book"] += 1
        res = []
        for aid, a in agg.items():
            sp = round(a["spend"], 2); ld = a["leads"]
            rm = rate_metrics(a["imp"], a["clicks"], a["spend"], a["reach"])
            q = qmap.get(aid)
            book = q["book"] if q else None
            res.append({"m": a["m"], "campaign": a["campaign"], "adset": a["adset"],
                        "act": (aid in liveA) if liveA is not None else True,
                        "spend": sp, "leads": ld,
                        "cpl": round(sp / ld, 2) if ld else None,
                        "ctr": rm["ctr"], "freq": rm["freq"], "cpm": rm["cpm"],
                        "book": book,
                        "cpa": round(sp / book, 2) if book else None, "q": q})
        res.sort(key=lambda x: (x.get("act") is False, -(x["spend"] or 0)))
        out[key] = res
        print("  ад-сети [%-6s]: %d рядків" % (key, len(res)))
    return out

RANK_FIELDS = ("quality_ranking", "engagement_rate_ranking", "conversion_rate_ranking")

def fetch_rankings(dfrom, dto):
    """Оцінки Meta по оголошеннях (якість / залученість / конверсія) за період.
    Окремий запит: якщо Meta їх не віддасть, креативи рахуються як раніше."""
    if not META_TOKEN:
        return {}
    params = {"level": "ad", "fields": "ad_id," + ",".join(RANK_FIELDS),
              "time_range": json.dumps({"since": dfrom, "until": dto}),
              "limit": "500", "access_token": META_TOKEN}
    out = {}
    for acc in ACCOUNTS:
        url = "%s/act_%s/insights?%s" % (GRAPH_API, acc, urllib.parse.urlencode(params))
        try:
            while url:
                payload = http_json(url)
                for r in payload.get("data", []):
                    rk = {f[0]: r.get(f) for f in RANK_FIELDS
                          if r.get(f) and r.get(f) != "UNKNOWN"}   # q / e / c
                    if rk and r.get("ad_id"):
                        out[str(r["ad_id"])] = rk
                url = (payload.get("paging") or {}).get("next")
        except Exception as e:
            if acc == ACCOUNT:
                raise
            print("  rankings act_%s FAIL (кабінет пропущено):" % acc, str(e)[:200])
    return out

def build_creatives(periods, bk, raw_map):
    live = ({str(x.get("id")) for x in _graph_all("ads", "id,effective_status", live_only=True)
             if x.get("effective_status") == "ACTIVE"} if META_TOKEN else None)
    out = {}
    for key, (dfrom, dto) in periods.items():
        try:
            ads = meta_rows(["campaign", "adset_name", "ad_id", "ad_name", "spend",
                             "impressions", "clicks", "reach", "actions_lead"], dfrom, dto)
        except Exception as e:
            print("  creatives period FAIL", key, "->", e); continue
        agg = {}
        for r in ads:
            kind, m = classify_row(r.get("campaign"), r.get("adset_name"))
            if m is None: continue
            aid = str(r.get("ad_id") or "")
            if not aid: continue
            a = agg.setdefault(aid, {"m": m, "campaign": r.get("campaign"),
                                     "adset": r.get("adset_name"), "ad": r.get("ad_name"),
                                     "spend": 0.0, "leads": 0,
                                     "imp": 0.0, "clicks": 0.0, "reach": 0.0})
            if r.get("ad_name"):    a["ad"] = r.get("ad_name")
            if r.get("adset_name"): a["adset"] = r.get("adset_name")
            a["spend"] += num(r.get("spend")); a["leads"] += int(num(r.get("actions_lead")))
            a["imp"] += num(r.get("impressions")); a["clicks"] += num(r.get("clicks"))
            a["reach"] += num(r.get("reach"))
        # квіз-ліди: підбираємо оголошення по «quiz» у назві + збігу utm_content;
        # якщо однакове оголошення живе в кількох квіз-адсетах (старий + новий) —
        # звужуємо по назві адсета з utm_term, далі по даті ліда проти префікса адсета
        def _quiz_ad(hit, cd):
            want = str(hit.get("ad") or "").lower()
            cands = [a_id for a_id, a_ in agg.items()
                     if "quiz" in str(a_.get("ad") or "").lower()
                     and (not want or want in str(a_.get("ad") or "").lower())]
            if len(cands) > 1:
                wantset = str(hit.get("adset") or "").strip().lower()
                if wantset:
                    c2 = [a_id for a_id in cands
                          if str(agg[a_id].get("adset") or "").strip().lower() == wantset]
                    if not c2 and _name_date(wantset):   # застарілий utm_term -> датний префікс
                        c2 = [a_id for a_id in cands
                              if _name_date(agg[a_id].get("adset")) == _name_date(wantset)]
                    if c2:
                        cands = c2
            if len(cands) > 1:
                return _pick_by_date(cands, lambda a: agg[a].get("adset"), cd)
            return cands[0] if len(cands) == 1 else None
        def _byname_ad(hit):
            # картки KeyCRM без ad_id: оголошення за назвою (utm_content) у тому ж ад-сеті (utm_term)
            want = str(hit.get("ad") or "").strip().lower()
            if not want:
                return None
            c = [a_id for a_id, a_ in agg.items() if str(a_.get("ad") or "").strip().lower() == want]
            wset = str(hit.get("adset") or "").strip().lower()
            if len(c) > 1 and wset:
                c = [a_id for a_id in c if str(agg[a_id].get("adset") or "").strip().lower() == wset] or c
            camp = str(hit.get("campaign") or "").strip().lower()
            if len(c) > 1 and camp:
                c = [a_id for a_id in c if str(agg[a_id].get("campaign") or "").strip().lower() == camp] or c
            return c[0] if c else None
        bmap = {}
        for L, hit in attributed_leads(bk, raw_map):
            if not L["bk"] or not _in_period(L["cd"], dfrom, dto):
                continue
            aid_h = hit["ad_id"] or (_quiz_ad(hit, L["cd"]) if hit.get("quiz") else
                                     (_byname_ad(hit) if hit.get("byname") else None))
            if aid_h:
                bmap[aid_h] = bmap.get(aid_h, 0) + 1
        try:
            ranks = fetch_rankings(dfrom, dto)
        except Exception as e:
            ranks = {}
            print("  rankings period FAIL", key, "->", str(e)[:120])
        res = []
        for aid, a in agg.items():
            sp = round(a["spend"], 2); ld = a["leads"]
            rm = rate_metrics(a["imp"], a["clicks"], a["spend"], a["reach"])
            book = bmap.get(aid, 0) if (bk and a["m"] in bk) else None
            res.append({"m": a["m"], "name": a["ad"], "adset": a["adset"], "campaign": a["campaign"],
                        "act": (aid in live) if live is not None else True,
                        "spend": sp, "leads": ld,
                        "cpl": round(sp / ld, 2) if ld else None,
                        "book": book,
                        "cpa": round(sp / book, 2) if book else None,
                        "conv": round(book / ld * 100, 1) if (book is not None and ld) else None,
                        "ctr": rm["ctr"], "freq": rm["freq"], "cpm": rm["cpm"],
                        "rank": ranks.get(aid)})
        res.sort(key=lambda c: (not c["act"], c["cpa"] if c["cpa"] is not None else 1e9))
        out[key] = res
        print("  creatives [%-6s]: %d рядків" % (key, len(res)))
    return out

def _local_date(ts):
    s = str(ts or "")
    try:
        if len(s) >= 5 and s[-5] in "+-" and ":" not in s[-5:]:
            s = s[:-2] + ":" + s[-2:]
        return datetime.datetime.fromisoformat(s).astimezone(TZ).date().isoformat()
    except Exception:
        return s[:10]

def _budget_amt(v):
    if isinstance(v, str) and v[:1] in "{[":
        try: v = json.loads(v)
        except Exception: pass
    if isinstance(v, dict):
        for k in ("daily_budget", "lifetime_budget", "budget", "new_value", "old_value", "value", "amount"):
            if v.get(k) is not None:
                v = v[k]; break
    return round(num(v) / 100.0, 2) if num(v) > 0 else None

def fetch_scaling():
    if not META_TOKEN:
        return None
    adsets = _graph_all("adsets", "id,name,daily_budget,lifetime_budget,start_time,end_time,"
                                  "effective_status,created_time,campaign{id,name,daily_budget}",
                        live_only=True)
    events = {}
    try:
        for ev in _graph_all("activities", "event_time,event_type,object_id,extra_data",
                             {"since": DATE_FROM, "limit": "500"}):
            et = str(ev.get("event_type") or "").lower()
            if "budget" not in et:
                continue
            oid = str(ev.get("object_id") or "")
            t = str(ev.get("event_time") or "")
            if not oid or (oid in events and t <= events[oid]["t"]):
                continue
            old = new = None
            try:
                x = ev.get("extra_data") or {}
                if isinstance(x, str):
                    x = json.loads(x or "{}")
                old = _budget_amt(x.get("old_value")); new = _budget_amt(x.get("new_value"))
            except Exception:
                pass
            events[oid] = {"t": t, "old": old, "new": new}
    except Exception as e:
        print("  activities FAIL:", str(e)[:120])
    out = []
    for a in adsets:
        if a.get("effective_status") != "ACTIVE":
            continue
        camp = a.get("campaign") or {}
        kind, m = classify_row(camp.get("name"), a.get("name"))
        if m is None:
            continue
        b = a.get("daily_budget"); lvl = "adset"; evt_id = str(a.get("id"))
        if not num(b) and num(camp.get("daily_budget")):
            b = camp.get("daily_budget"); lvl = "campaign"; evt_id = str(camp.get("id"))
        if not num(b) and num(a.get("lifetime_budget")):
            # бюджет на термін -> рівний еквівалент на день (lifetime ÷ днів між start і end)
            try:
                p = lambda s: datetime.datetime.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S")
                days = (p(a.get("end_time")) - p(a.get("start_time"))).total_seconds() / 86400.0
                if days > 0:
                    b = num(a.get("lifetime_budget")) / days; lvl = "lifetime"
            except Exception:
                pass
        ev = events.get(evt_id)
        chg = None
        if ev:
            chg = {"date": str(ev["t"])[:10], "time": None, "from": ev["old"], "to": ev["new"]}
        out.append({"m": m, "adset": a.get("name"), "campaign": camp.get("name"),
                    "budget": round(num(b) / 100.0, 2) if num(b) else None,
                    "lvl": lvl, "created": _local_date(a.get("created_time")), "chg": chg})
    return out

# ---------------- MAIN ----------------
def main():
    rows = fetch_meta()          # None = Meta недоступна, старі числа лишаються

    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            cur = json.load(f)
    except Exception:
        cur = {"managers": {}}
    cur.setdefault("managers", {})

    # вузли напрямків: створюємо, коли напрямок з'явився в кампаніях кабінету;
    # start нового вузла = перший день з витратами (щоб не тягнути хвіст нулів з 15.08
    # і щоб алерти брифа не вважали свіжий напрямок старим)
    seen_dirs = set(); first_sp = {}
    for r in (rows or []):
        kind, m = classify_row(r.get("campaign"), r.get("adset_name"))
        if not m: continue
        seen_dirs.add(m)
        if num(r.get("spend")) > 0:
            d = str(r.get("date"))[:10]
            if d and (m not in first_sp or d < first_sp[m]):
                first_sp[m] = d
    for m in seen_dirs:
        if m not in cur["managers"]:
            cur["managers"][m] = {"city": CITY_OF.get(m, ""), "start": first_sp.get(m) or DATE_FROM}
            print("новий напрямок у data.json:", m, "start", cur["managers"][m]["start"])

    out = json.loads(json.dumps(cur))
    out["updated"] = datetime.datetime.now(TZ).replace(microsecond=0).isoformat()
    # rows is None = Meta не відповіла (протухлий токен тощо): денні ряди лишаються старі,
    # тому чесно позначаємо «stale» — сайт і бриф покажуть алерт замість тихого замерзання
    out["metaSource"] = "graph" if rows is not None else "graph-stale"
    out["metaToken"]  = meta_token_info()
    out["periodNote"] = "кабінети ad5 + ad6 + ad7 · дані з 15.08 (старт Ірини) · оновлюється кожні 2 год"

    if rows is not None:
        lead_spend = {m: {} for m in out["managers"]}
        lead_leads = {m: {} for m in out["managers"]}
        camp_days = {}
        for r in rows:
            kind, m = classify_row(r.get("campaign"), r.get("adset_name"))
            if m is None or m not in out["managers"]:
                continue
            d = str(r.get("date"))[:10]
            sp = round(num(r.get("spend")), 4); ld = int(num(r.get("actions_lead")))
            lead_spend[m][d] = lead_spend[m].get(d, 0.0) + sp
            lead_leads[m][d] = lead_leads[m].get(d, 0) + ld
            cn = str(r.get("campaign") or "")
            if cn and m == "Стомат Квіз":
                cn += " · квіз"
            if cn:
                cd_ = camp_days.setdefault(cn, {"m": m, "days": {}})["days"].setdefault(d, [0.0, 0])
                cd_[0] += sp; cd_[1] += ld

        # кампанійний зріз (для звіту)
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
                return {"spend": sp, "leads": ld,
                        "days": sum(1 for d in _ds if d.startswith(pref)),
                        "cpl": round(sp / ld, 2) if ld else None}
            camps.append({"name": cn, "m": c["m"], "start": alld[0], "stop": alld[-1],
                          "active": alld[-1] >= _yst, "month": _agg(_mp), "pmonth": _agg(_pp)})
        camps.sort(key=lambda x: -(x["month"]["spend"] or x["pmonth"]["spend"] or 0))
        out["campaigns"] = camps

        for m, node in out["managers"].items():
            dates = daterange(node["start"], TODAY)
            spend = [round(lead_spend.get(m, {}).get(d, 0.0), 2) for d in dates]
            leads = [lead_leads.get(m, {}).get(d, 0) for d in dates]
            cpl = [(round(spend[i] / leads[i], 2) if leads[i] > 0 else None) for i in range(len(dates))]
            tot_s = round(sum(spend), 2); tot_l = sum(leads)
            node["dates"] = dates; node["spend"] = spend; node["leads"] = leads; node["cpl"] = cpl
            node["totalSpend"] = tot_s; node["totalLeads"] = tot_l
            node["avgCpl"] = round(tot_s / tot_l, 2) if tot_l > 0 else None
            node["check"] = check_usd_node(m)

    # ---- записи з таблиці (м'яко: на помилці старі числа лишаються) ----
    try:
        raw_idx, raw_stats = fetch_raw_index()
    except Exception as e:
        print("raw index FAIL:", e); raw_idx, raw_stats = {}, {}
    # якщо сира вкладка, яка читалась минулого разу, цього разу не прочиталась (збій
    # моста Apps Script) — атрибуція записів по її напрямку дасть нулі. Тоді ад-сети/
    # креативи НЕ перебудовуємо, а лишаємо попередні (17.09 21:09 Відень так «обнулився»)
    _prev_tabs = set(((cur.get("_diag") or {}).get("rawTabs") or {}).keys())
    _raw_missing = sorted(_prev_tabs - set(raw_stats.keys()))
    if _raw_missing:
        print("СИРІ ВКЛАДКИ НЕ ПРОЧИТАЛИСЬ:", ", ".join(_raw_missing), "-> ад-сети/креативи лишаю попередні")
    # ---- KeyCRM: статуси нових лідів (з 16.11) адміни ставлять там ----
    crm_rows, crm_stats, crm_failed, crm_err = None, {}, False, ""
    try:
        crm_rows, crm_hits, crm_stats = fetch_keycrm()
        for _ph, _h in (crm_hits or {}).items():
            if _ph not in raw_idx:       # сира вкладка Meta має ad_id — вона точніша
                raw_idx[_ph] = _h
    except Exception as e:
        crm_failed = True
        crm_err = str(e)[:160]
        print("KeyCRM FAIL -> записи й ад-сети лишаю з минулого запуску:", crm_err)
    # Стан KeyCRM для алерту на сайті й у брифі. 27–30.11 ключ віддавав HTTP 401 три дні,
    # а дашборд мовчки показував записи станом на 27.11 (у _diag лише ланцюжок "failed").
    _prev_ks = cur.get("keycrmStatus") or {}
    _prev_kc = (cur.get("_diag") or {}).get("keycrm")
    _kc_good = _prev_kc
    while isinstance(_kc_good, dict) and _kc_good.get("failed"):
        _kc_good = _kc_good.get("stats") if "stats" in _kc_good else _kc_good.get("prev")
    _kc_good = _kc_good if isinstance(_kc_good, dict) else {}
    _kc_prev_failed = (_prev_ks.get("ok") is False) or bool(isinstance(_prev_kc, dict) and _prev_kc.get("failed"))
    if not KEYCRM_KEY:
        out["keycrmStatus"] = {"off": True}
    elif crm_failed:
        _last_ok = _prev_ks.get("lastOk") or max(
            [str(v.get("last") or "") for v in _kc_good.values() if isinstance(v, dict)] or [""])
        out["keycrmStatus"] = {"ok": False, "err": crm_err,
                               "since": (_prev_ks.get("since") if _prev_ks.get("ok") is False else "")
                                        or out["updated"],
                               "lastOk": _last_ok, "auth": " 401" in crm_err or " 403" in crm_err}
    else:
        out["keycrmStatus"] = {"ok": True, "lastOk": out["updated"]}
    if crm_failed:
        bk = None                        # без KeyCRM нові записи «зникли б» — краще старі числа
        _raw_missing = (_raw_missing or []) + ["KeyCRM"]
    else:
        try:
            bk = compute_bookings(raw_idx, crm_rows)
        except Exception as e:
            print("BOOKINGS failed -> carrying over:", e); bk = None
    if bk:
        reg = cur.get("_bookReg") or {}
        # дата СТАРТУ запуску, не поточний момент: вечірній рефреш стартує ~23:59 і
        # закінчує читати таблиці вже після півночі — now() тут занулював би
        # bookingsToday за день, що закривається (бриф 01.09 прийшов з нулями)
        today_local = TODAY
        new_reg = dict(reg)
        for m, v in bk.items():
            if m not in out["managers"]:
                out["managers"][m] = {"city": CITY_OF.get(m, ""), "start": DATE_FROM}
            node = out["managers"][m]
            node["bookings"] = v["bookings"]
            node["bookings7d"] = v["bookings7d"]
            node["bookings3d"] = v.get("bookings3d", 0)
            node["bookings1d"] = v["bookings1d"]
            node["bookingsYest"] = v["bookingsYest"]
            node["bookingsMonth"] = v["bookingsMonth"]
            node["bookingsPrevMonth"] = v.get("bookingsPrevMonth", 0)
            node["q"] = v["q"]
            node["kons"] = v.get("kons")   # записи-консультації по періодах (дата ліда)
            node["inst"] = v.get("inst")   # записи-установки по періодах (дата ліда)
            _bd = {}
            for L in v.get("leadsQ", []):
                if L.get("bk") and L.get("cd"):
                    _bd[L["cd"]] = _bd.get(L["cd"], 0) + 1
            node["bookingsDay"] = [_bd.get(d, 0) for d in node.get("dates", [])]
            booked_set = set(v["booked_keys"])
            mreg = dict(reg.get(m) or {})
            # після збою KeyCRM записи за дні простою приходять пачкою — це не «нові сьогодні»
            migrate = m not in reg or _kc_prev_failed
            for kk in booked_set:
                if kk not in mreg:
                    mreg[kk] = "" if migrate else today_local
            # інваріант: позначка запису не старіша за лід — запис ліда, створеного
            # СЬОГОДНІ, рахуємо «сьогоднішнім» навіть при міграції нового напрямку
            # (інакше в день появи напрямку його записи не видно в смузі «сьогодні»)
            for kk in list(mreg):
                if not mreg[kk] and kk.split("|", 1)[-1] == today_local:
                    mreg[kk] = today_local
            mreg = {kk: d for kk, d in mreg.items() if kk in booked_set}
            new_reg[m] = mreg
            node["bookingsToday"] = sum(1 for d in mreg.values() if d == today_local)
        out["_bookReg"] = new_reg
        # ---- перевірка повноти даних: чи ліди CRM за 7 днів знаходять привʼязку до
        # оголошення у сирих вкладках (fbK/fbT/...). Якщо форму в Meta оновили, у неї
        # новий id, і експорт у Google Таблиці до нової версії не підключений — сира
        # вкладка «замерзає», записи перестають потрапляти в ад-сети/креативи (21.09:
        # Київ 20 записів на картці і 2 в ад-сетах). Алерт на дашборді + в брифі.
        try:
            _d7 = (datetime.date.fromisoformat(TODAY) - datetime.timedelta(days=6)).isoformat()
            _raw_last = {}
            for _ph, _h in raw_idx.items():
                _m = _h.get("m"); _ct = str(_h.get("ct") or "")
                if _m and _ct > _raw_last.get(_m, ""):
                    _raw_last[_m] = _ct
            chk = {}
            for m, v in bk.items():
                if m.startswith("Инста"):
                    continue             # переписки Direct до оголошень не привʼязуються — це не збій
                n = k = nb = kb = 0
                for L in v.get("leadsQ", []):
                    if not L.get("cd") or L["cd"] < _d7:
                        continue
                    hit = raw_idx.get(L["ph"])
                    ok = bool(hit and (hit.get("ad_id") or hit.get("adset_id") or hit.get("quiz")
                                       or hit.get("byname")))
                    n += 1; k += 1 if ok else 0
                    if L.get("bk"):
                        nb += 1; kb += 1 if ok else 0
                chk[m] = {"leads7": n, "matched7": k, "book7": nb, "bookMatched7": kb,
                          "rawLast": _raw_last.get(m, ""),
                          "ok": (n == 0) or (k >= n * 0.8)}
            out["dataCheck"] = chk
            for m, c in chk.items():
                if not c["ok"]:
                    print("  ПЕРЕВІРКА ДАНИХ: %s — з %d лідів за 7 дн. привʼязано %d (сира вкладка востаннє %s)"
                          % (m, c["leads7"], c["matched7"], c["rawLast"] or "?"))
        except Exception as e:
            print("dataCheck failed:", e)

    # ---- періодні метрики + ад-сети/креативи ----
    td = datetime.date.fromisoformat(TODAY)
    yest_s = (td - datetime.timedelta(days=1)).isoformat()
    # лише закриті дні (Ірина, 18.10): сьогоднішній неповний день у періоди не входить
    d3from = (td - datetime.timedelta(days=3)).isoformat()
    d7from = (td - datetime.timedelta(days=7)).isoformat()
    _ymd = td - datetime.timedelta(days=1)
    mstart = _ymd.replace(day=1).isoformat()
    _pme = _ymd.replace(day=1) - datetime.timedelta(days=1)
    _pms = _pme.replace(day=1)
    PERIODS = {"yest": (yest_s, yest_s), "d3": (d3from, yest_s), "d7": (d7from, yest_s),
               "month": (mstart, yest_s),
               "pmonth": (_pms.isoformat(), _pme.isoformat()),
               "all": (DATE_FROM, TODAY)}

    if rows is not None:
        try:
            pmx = {}
            for key, (dfrom, dto) in PERIODS.items():
                prow = meta_rows(["campaign", "adset_id", "adset_name",
                                  "spend", "impressions", "clicks", "reach"], dfrom, dto)
                agg = {}
                for r in prow:
                    kind, m = classify_row(r.get("campaign"), r.get("adset_name"))
                    if m is None: continue
                    a = agg.setdefault(m, {"imp": 0.0, "clicks": 0.0, "spend": 0.0, "reach": 0.0})
                    a["imp"] += num(r.get("impressions")); a["clicks"] += num(r.get("clicks"))
                    a["spend"] += num(r.get("spend"));     a["reach"] += num(r.get("reach"))
                for m, a in agg.items():
                    pmx.setdefault(m, {})[key] = rate_metrics(a["imp"], a["clicks"], a["spend"], a["reach"])
            for m, node in out["managers"].items():
                if m in pmx:
                    node["m"] = pmx[m]
        except Exception as e:
            print("period metrics failed:", e)

        raw_map = {ph: h for ph, h in raw_idx.items()
                   if h.get("ad_id") or h.get("adset_id") or h.get("quiz") or h.get("byname")}

        def _merge_periods(field, fresh):
            if not fresh:
                print(field, "failed -> carrying over"); return
            prev = out.get(field)
            if isinstance(prev, dict):
                merged = dict(prev); merged.update(fresh); fresh = merged
            out[field] = fresh
        if _raw_missing:
            print("creatives/adsets: carry over (сирі вкладки неповні)")
        else:
            try:
                _merge_periods("creatives", build_creatives(PERIODS, bk, raw_map))
            except Exception as e:
                print("creatives failed:", e)
            try:
                _merge_periods("adsets", build_adsets(PERIODS, bk, raw_map))
            except Exception as e:
                print("adsets failed:", e)

        try:
            sc = fetch_scaling()
            if sc is not None:
                out["scaling"] = sc
        except Exception as e:
            print("scaling failed:", str(e)[:120])

    # ---- факт адміністраторів (окрема таблиця) ----
    try:
        fd = fetch_admin_fact()
        if fd:
            out["factDaily"] = fd
            out["factGroup"] = FACT_GROUP
            months = {}
            for who, days in fd.items():
                for d, n in days.items():
                    months.setdefault(d[:7], {})
                    months[d[:7]][who] = months[d[:7]].get(who, 0) + n
            out["factBookings"] = months
            print("факт адміна:", ", ".join(
                "%s %d" % (k, sum(v.values())) for k, v in sorted(fd.items())))
        else:
            print("факт адміна: порожньо -> лишаю попередній")
    except Exception as e:
        print("факт адміна failed:", str(e)[:140], "-> лишаю попередній")

    # при збої зберігаємо попередній список вкладок, щоб наступний запуск знову звіряв з повним набором
    out["_diag"] = {"rawTabs": (dict(((cur.get("_diag") or {}).get("rawTabs") or {}), **raw_stats)
                                if _raw_missing else raw_stats),
                    # при збої — останні добрі stats (без вкладеного ланцюжка "prev", що ріс щозапуску)
                    "keycrm": ({"failed": True, "err": crm_err, "stats": _kc_good}
                               if crm_failed else (crm_stats if KEYCRM_KEY else {"off": True}))}
    # залишок лідів плану ADSQuiz (див. ADSQUIZ_PLAN); None, якщо квіз-лист не прочитався
    _qs = (raw_stats.get("Квіз Ирина") or {}).get("since_base")
    out["adsquiz"] = {"baseAt": ADSQUIZ_PLAN["base_at"], "baseLeft": ADSQUIZ_PLAN["base_left"],
                      "since": _qs, "left": (ADSQUIZ_PLAN["base_left"] - _qs) if _qs is not None else None,
                      "newUrl": "https://viniry-kyiv.github.io"}

    for m, node in out["managers"].items():
        b = node.get("bookings") or 0
        ts = node.get("totalSpend") or 0; tl = node.get("totalLeads") or 0
        node["cpa"] = round(ts / b, 2) if b and ts else None
        node["conv"] = round(b / tl * 100, 1) if tl > 0 else None

    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    compact = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        f.write(compact)
    print("updated", out["updated"], "| bytes", len(compact))
    for m, node in out["managers"].items():
        print("%-14s spend %-8s leads %-4s book %-3s" % (
            m, node.get("totalSpend"), node.get("totalLeads"), node.get("bookings")))

if __name__ == "__main__":
    main()
