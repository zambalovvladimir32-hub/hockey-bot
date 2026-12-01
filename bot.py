import telebot
import time
import os
import sys
import threading
import re
import json
from playwright.sync_api import sync_playwright

# ==========================================
# ⚙️ 1. НАСТРОЙКИ, ТОКЕНЫ И ТРИГГЕРЫ ⚙️
# ==========================================
TOKEN = os.environ.get('BOT_TOKEN') or os.environ.get('TELEGRAM_TOKEN')
ADMIN_ID = os.environ.get('ADMIN_ID')
CHANNEL_ID = os.environ.get('CHANNEL_ID')
WHITELIST_FILE = "whitelist.json"

if not TOKEN or not TOKEN.strip():
    print("❌ ОШИБКА: BOT_TOKEN / TELEGRAM_TOKEN пустой!")
    sys.exit(1)

TOKEN = TOKEN.strip()
bot = telebot.TeleBot(TOKEN)

# 🚨 ТРИГГЕРЫ ЛАЙВА И АНАЛИТИКИ 🚨
STRATEGY_MAX_GOALS = 1          # Максимум голов в 1-м периоде
STRATEGY_MIN_SHOTS = 13         # Минимум бросков в створ на двоих
STRATEGY_MIN_PIM = 4            # Минимум штрафного времени на двоих
STRATEGY_MIN_PROBABILITY = 70   # МИНИМАЛЬНАЯ ВЕРОЯТНОСТЬ ГОЛА ВО 2-М ПЕРИОДЕ (%)

# ⚙️ НАСТРОЙКИ VAR-КОНТРОЛЯ
VAR_CONFIRM_SECONDS = 120       # Сколько секунд ждать, чтобы убедиться, что гол не отменили (2 мин)
VAR_MIN_CYCLES = 3              # Минимум циклов проверки подряд с сохранением счета
SCAN_INTERVAL = 30              # Пауза между сканами радар-системы (30 сек)
FALLBACK_WITHOUT_HISTORY = True # Если сайт не отдал историю вообще — давать сигнал по лайв-стате

processed_matches = set()
tracked_matches = {}

# 🏆 БАЗОВЫЙ БЕЛЫЙ СПИСОК (20 лиг)
HARDCODED_WHITELIST = [
    "AUSTRIA: ICE Hockey League",
    "AUSTRIA: ICE Hockey League - Play Offs",
    "CZECH REPUBLIC: Extraliga",
    "CZECH REPUBLIC: Maxa liga - Play Offs",
    "EUROPE: Champions League - Play Offs",
    "FINLAND: Liiga",
    "FINLAND: Mestis - Play Offs",
    "FINLAND: Mestis - Relegation",
    "GERMANY: DEL",
    "GERMANY: DEL2",
    "NORWAY: EHL - Play Offs",
    "NORWAY: EHL - Relegation",
    "POLAND: Polish Hockey League - Play Offs",
    "RUSSIA: KHL",
    "SWEDEN: HockeyAllsvenskan",
    "SWEDEN: SHL",
    "SWITZERLAND: National League",
    "USA: AHL",
    "USA: NHL",
    "USA: SPHL"
]

def load_whitelist():
    leagues = set(HARDCODED_WHITELIST)
    if os.path.exists(WHITELIST_FILE):
        try:
            with open(WHITELIST_FILE, "r", encoding="utf-8") as f:
                user_leagues = json.load(f)
                leagues.update(user_leagues)
        except Exception: 
            pass
    return leagues

WHITELIST = load_whitelist()

def escape_html(text):
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def check_league_match(league_str_lower):
    for wl_league in WHITELIST:
        base_league = wl_league.split(" - ")[0].strip().lower()
        parts = [p.strip() for p in base_league.split(':')]
        
        if len(parts) >= 2:
            country_match = (parts[0] in league_str_lower) or (parts[0] == "czech republic" and "czechia" in league_str_lower)
            league_match = (parts[-1] in league_str_lower) or (parts[-1] == "ehl" and "elitehockey" in league_str_lower) or (parts[-1] == "del" and "deutsche" in league_str_lower)
            if country_match and league_match:
                return wl_league
        else:
            if base_league in league_str_lower:
                return wl_league
    return None

def send_signal(message_text):
    if not CHANNEL_ID:
        print(message_text)
        return
    try:
        bot.send_message(CHANNEL_ID, message_text, parse_mode="HTML", disable_web_page_preview=True)
        print("   📨 Сообщение в канал успешно отправлено!")
    except Exception as e:
        print(f"   ❌ Ошибка отправки в TG: {e}")


# ==================================================
# 🧠 2. АНАЛИТИЧЕСКОЕ ЯДРО (ВЕРОЯТНОСТЬ ГОЛА)
# ==================================================
def get_p2_hits(ids, context, api_domain, api_headers):
    """Считает, в скольких матчах из списка был забит минимум 1 гол во 2-м периоде"""
    hits = 0
    valid = 0
    for p_id in ids:
        try:
            url_det = f"{api_domain}/2/x/feed/dc_1_{p_id}"
            resp_det = context.request.get(url_det, headers=api_headers)
            text_det = resp_det.text()
            
            bc = re.search(r"¬BC÷(\d+)", text_det)
            bd = re.search(r"¬BD÷(\d+)", text_det)
            
            if bc and bd:
                goals = int(bc.group(1)) + int(bd.group(1))
                if goals > 0:
                    hits += 1
                valid += 1
        except Exception:
            continue
    return hits, valid


def check_recent_form_probability(context, match_id, main_page, api_domain, api_headers):
    """
    Высчитывает математическую вероятность гола на основе последних 10 матчей Хозяев и Гостей
    """
    print(f"   🕵️‍♂️ Анализ формы и вероятностей (последние 10 игр): {match_id}")
    home_ids = []
    away_ids = []

    # --- ПОПЫТКА 1: СКРЫТЫЙ API (Разбивка на блоки Хозяева / Гости) ---
    try:
        urls = [
            f"{api_domain}/2/x/feed/d_hh_{match_id}_en_1",
            f"{api_domain}/2/x/feed/df_hh_1_{match_id}"
        ]
        text = ""
        for url in urls:
            resp = context.request.get(url, headers=api_headers)
            text = resp.text()
            # ~TC÷1 — Последние игры Хозяев, ~TC÷2 — Последние игры Гостей
            if "~TC÷1" in text and "~TC÷2" in text:
                break
                
        if "~TC÷1" in text and "~TC÷2" in text:
            tc1 = text.find("~TC÷1")
            tc2 = text.find("~TC÷2")
            tc3 = text.find("~TC÷3")
            
            home_block = text[tc1:tc2]
            away_block = text[tc2:tc3] if tc3 != -1 else text[tc2:]
            
            h_raw = re.findall(r'(?:KP|AA)÷([a-zA-Z0-9]{8})', home_block)
            a_raw = re.findall(r'(?:KP|AA)÷([a-zA-Z0-9]{8})', away_block)
            
            # Берем уникальные, исключаем текущий матч, ограничиваем до 10 штук
            home_ids = list(dict.fromkeys([i for i in h_raw if i != match_id]))[:10]
            away_ids = list(dict.fromkeys([i for i in a_raw if i != match_id]))[:10]
            
            if home_ids and away_ids:
                print(f"   ⚡ API отдал матчи: Хозяева ({len(home_ids)}), Гости ({len(away_ids)})")
    except Exception:
        pass

    # --- ПОПЫТКА 2: ОРГАНИЧЕСКИЙ КЛИК (Если API не ответил) ---
    if not home_ids or not away_ids:
        print("   ⚠️ API не отдал форму. Включаю органический парсинг...")
        match_page = None
        try:
            with context.expect_page(timeout=10000) as new_page_info:
                main_page.evaluate(f"let el = document.getElementById('g_4_{match_id}'); if(el) el.click();")
            
            match_page = new_page_info.value
            match_page.wait_for_load_state("domcontentloaded")
            time.sleep(2)
            
            match_page.evaluate('''() => {
                let link = document.querySelector('a[href*="/h2h"]');
                if(link) link.click();
                else {
                    let tabs = document.querySelectorAll('.tabs__tab, a, button');
                    for(let t of tabs) {
                        if(t.innerText && (t.innerText.includes('H2H') || t.innerText.includes('Очные'))) { t.click(); break; }
                    }
                }
            }''')
            time.sleep(3.5)
            
            data = match_page.evaluate(f'''() => {{
                let hIds = [];
                let aIds = [];
                let sections = document.querySelectorAll('.h2h__section');
                if(sections.length >= 2) {{
                    // Секция 1: Хозяева
                    let hLinks = sections[0].querySelectorAll('a[href*="/match/"]');
                    hLinks.forEach(l => {{ let m = l.href.match(/\\/match\\/([a-zA-Z0-9]{{8}})/); if(m && m[1]!=="{match_id}") hIds.push(m[1]); }});
                    
                    // Секция 2: Гости
                    let aLinks = sections[1].querySelectorAll('a[href*="/match/"]');
                    aLinks.forEach(l => {{ let m = l.href.match(/\\/match\\/([a-zA-Z0-9]{{8}})/); if(m && m[1]!=="{match_id}") aIds.push(m[1]); }});
                }}
                return {{home: [...new Set(hIds)].slice(0,10), away: [...new Set(aIds)].slice(0,10)}};
            }}''')
            
            home_ids = data['home']
            away_ids = data['away']
            print(f"   ✅ Органика нашла матчи: Хозяева ({len(home_ids)}), Гости ({len(away_ids)})")
            match_page.close()
        except Exception:
            try:
                if match_page: match_page.close()
            except: pass

    if not home_ids or not away_ids:
        print(f"   ⚠️ История последних игр недоступна для {match_id}.")
        return None, None, None, None, None

    # --- РАСЧЕТ ВЕРОЯТНОСТЕЙ ---
    home_hits, home_valid = get_p2_hits(home_ids, context, api_domain, api_headers)
    away_hits, away_valid = get_p2_hits(away_ids, context, api_domain, api_headers)

    if home_valid == 0 or away_valid == 0:
        return None, None, None, None, None

    home_prob = (home_hits / home_valid) * 100
    away_prob = (away_hits / away_valid) * 100
    avg_prob = (home_prob + away_prob) / 2
    
    print(f"   📈 ВЕРОЯТНОСТЬ: {avg_prob:.1f}% | Хозяева: {home_hits}/{home_valid} ({home_prob:.1f}%) | Гости: {away_hits}/{away_valid} ({away_prob:.1f}%)")
    
    return avg_prob, home_prob, away_prob, f"{home_hits}/{home_valid}", f"{away_hits}/{away_valid}"


# ==================================================
# 🚀 3. ОТПРАВКА СИГНАЛА И ПОСТАНОВКА НА СЛЕЖКУ
# ==================================================
def analyze_and_send(m_data, context, main_page, api_domain, api_headers):
    m_id = m_data['id']
    avg_prob, h_prob, a_prob, h_str, a_str = check_recent_form_probability(context, m_id, main_page, api_domain, api_headers)
    
    safe_league = escape_html(m_data['beautiful_league'])
    safe_home = escape_html(m_data['home'])
    safe_away = escape_html(m_data['away'])
    goals_home = int(m_data['scoreHome'])
    goals_away = int(m_data['scoreAway'])
    total_goals = goals_home + goals_away

    sh_h, sh_a, sh_total = m_data['shots_home'], m_data['shots_away'], m_data['total_shots']
    pm_h, pm_a, pm_total = m_data['pm_home'], m_data['pm_away'], m_data['total_pm']

    msg = None

    # Сценарий 1: История получена и просчитана
    if avg_prob is not None:
        if avg_prob < STRATEGY_MIN_PROBABILITY:
            print(f"   🥶 Отмена! Слишком низкая вероятность гола: {avg_prob:.1f}% (Нужно {STRATEGY_MIN_PROBABILITY}%)")
            return
            
        msg = (
            f"🔥 <b>ИДЕАЛЬНАЯ ПУШКА НА 2-Й ПЕРИОД!</b> 🔥\n\n"
            f"🏆 <b>Лига:</b> {safe_league}\n"
            f"🏒 <b>Матч:</b> {safe_home} - {safe_away}\n"
            f"📊 <b>Счет 1-го периода:</b> {goals_home}:{goals_away}\n\n"
            
            f"📈 <b>ВЕРОЯТНОСТЬ ГОЛА (Форма команд): {avg_prob:.1f}%</b>\n"
            f"🏠 Хозяева: {h_str} матчей с голом во 2-м ({h_prob:.1f}%)\n"
            f"✈️ Гости: {a_str} матчей с голом во 2-м ({a_prob:.1f}%)\n\n"
            
            f"🎯 <b>Броски:</b> {sh_h}-{sh_a} (Всего: {sh_total}) | ⚖️ <b>Штраф:</b> {pm_h}-{pm_a} ({pm_total}м)\n\n"
            f"👁 <i>Матч взят под VAR-контроль 2-го периода!</i>\n"
            f"🔗 <a href='https://www.flashscore.com/match/{m_id}/#/match-summary/match-statistics/1'>Статистика матча</a>"
        )
    else:
        # Сценарий 2: История недоступна, работаем как старый безотказный бот
        if not FALLBACK_WITHOUT_HISTORY:
            return
        msg = (
            f"🔥 <b>ИДЕАЛЬНАЯ ПУШКА НА 2-Й ПЕРИОД!</b> 🔥\n\n"
            f"🏆 <b>Лига:</b> {safe_league}\n"
            f"🏒 <b>Матч:</b> {safe_home} - {safe_away}\n"
            f"⏱ <b>Статус:</b> Перерыв после 1-го периода\n"
            f"📊 <b>Счет:</b> {goals_home}:{goals_away} (Тотал ≤ {STRATEGY_MAX_GOALS} ✅)\n\n"
            f"🎯 <b>Броски в створ:</b> {sh_h} - {sh_a} (Всего {sh_total}, Норма {STRATEGY_MIN_SHOTS}+ ✅)\n"
            f"⚖️ <b>Штрафное время:</b> {pm_h} - {pm_a} мин. (Всего {pm_total}м, Норма {STRATEGY_MIN_PIM}+ ✅)\n\n"
            f"👁 <i>Беру матч под наблюдение (с защитой от отмены гола). Ждем шайбу!</i>\n"
            f"🔗 <a href='https://www.flashscore.com/match/{m_id}/#/match-summary/match-statistics/1'>Открыть статистику</a>"
        )

    if msg:
        send_signal(msg)
        tracked_matches[m_id] = {
            'home': m_data['home'],
            'away': m_data['away'],
            'league': m_data['beautiful_league'],
            'initial_goals': total_goals,
            'goal_detected_time': None,
            'confirm_cycles': 0,
            'last_score_str': f"{goals_home}:{goals_away}"
        }
        print(f"   🎯 ВЗЯТ НА СЛЕЖКУ: {m_data['home']} - {m_data['away']} (Исходный счет: {goals_home}:{goals_away})")


# ==================================================
# 🛡 4. МОДУЛЬ КОНТРОЛЯ 2-ГО ПЕРИОДА И ЗАЩИТЫ ОТ VAR
# ==================================================
def fetch_api_match_state(context, m_id, api_domain, api_headers):
    """Резервная проверка счета и 2-го периода напрямую через API"""
    try:
        url = f"{api_domain}/2/x/feed/dc_1_{m_id}"
        resp = context.request.get(url, headers=api_headers)
        data = resp.text()
        
        bc = re.search(r"¬BC÷(\d+)", data)
        bd = re.search(r"¬BD÷(\d+)", data)
        p2_goals = (int(bc.group(1)) + int(bd.group(1))) if (bc and bd) else None
        
        de = re.search(r"¬DE÷(\d+)", data)
        df = re.search(r"¬DF÷(\d+)", data)
        total_h = int(de.group(1)) if de else None
        total_a = int(df.group(1)) if df else None
        
        return total_h, total_a, p2_goals
    except Exception:
        return None, None, None

def process_tracked_matches(live_matches_dict, context, api_domain, api_headers):
    """Проверяет все матчи в слежке, защищая от ложных срабатываний при отмене гола (VAR)"""
    for m_id in list(tracked_matches.keys()):
        tracked = tracked_matches[m_id]
        m = live_matches_dict.get(m_id)

        api_h, api_a, p2_goals = fetch_api_match_state(context, m_id, api_domain, api_headers)

        if m:
            goals_home, goals_away, stageText = int(m['scoreHome']), int(m['scoreAway']), m['time']
        elif api_h is not None and api_a is not None:
            goals_home, goals_away, stageText = api_h, api_a, ""
        else:
            continue

        total_goals = goals_home + goals_away

        is_2nd_break = any(x in stageText for x in ['перерыв', 'break', 'pause', 'intermission', 'rust']) and any(x in stageText for x in ['2nd', '2-й', '2.'])
        is_3rd_or_later = any(x in stageText for x in ['3rd', '3-й', '3.', 'завершен', 'finished', 'конец', 'ft', 'ot', 'овертайм', 'буллиты', 'penalties'])

        # --- СЛУЧАЙ 1: НА ТАБЛО ЕСТЬ НОВЫЙ ГОЛ ---
        if total_goals > tracked['initial_goals']:
            if is_3rd_or_later and tracked['goal_detected_time'] is None and (p2_goals is not None and p2_goals == 0):
                msg = (
                    f"❌ <b>ПРОМАХ (МИНУС)</b> ❌\n\n"
                    f"🏆 <b>Лига:</b> {escape_html(tracked['league'])}\n"
                    f"🏒 <b>Матч:</b> {escape_html(tracked['home'])} - {escape_html(tracked['away'])}\n"
                    f"🛑 <b>Итог:</b> 2-й период засушили (шайбу забросили уже в 3-м).\n"
                    f"📉 <b>Текущий счет:</b> {goals_home}:{goals_away}"
                )
                print(f"   ☠️ ОТЧЕТ: МИНУС (Гол в 3-м). {tracked['home']} - {tracked['away']}")
                send_signal(msg)
                del tracked_matches[m_id]
                continue

            if tracked['goal_detected_time'] is None:
                tracked['goal_detected_time'] = time.time()
                tracked['confirm_cycles'] = 1
                tracked['last_score_str'] = f"{goals_home}:{goals_away}"
                print(f"   ⏳ [VAR-КОНТРОЛЬ] Гол в матче {tracked['home']} - {tracked['away']} ({goals_home}:{goals_away})! Ждем {VAR_CONFIRM_SECONDS} сек...")
                continue
            else:
                tracked['confirm_cycles'] += 1
                elapsed = int(time.time() - tracked['goal_detected_time'])
                print(f"   ⏳ [VAR-КОНТРОЛЬ] Гол держится ({goals_home}:{goals_away}) | Прошло: {elapsed}с/{VAR_CONFIRM_SECONDS}с | Цикл: {tracked['confirm_cycles']}/{VAR_MIN_CYCLES}")

                if (elapsed >= VAR_CONFIRM_SECONDS and tracked['confirm_cycles'] >= VAR_MIN_CYCLES) or is_2nd_break or is_3rd_or_later:
                    msg = (
                        f"✅ <b>ЦЕЛЬ ПОРАЖЕНА! (ГОЛ ВО 2-М ПЕРИОДЕ ПОДТВЕРЖДЕН)</b> ✅\n\n"
                        f"🏆 <b>Лига:</b> {escape_html(tracked['league'])}\n"
                        f"🏒 <b>Матч:</b> {escape_html(tracked['home'])} - {escape_html(tracked['away'])}\n"
                        f"🥅 <b>Счет стал:</b> {goals_home}:{goals_away} (Проверка VAR пройдена ✔️)\n"
                        f"💸 <i>Ставка официально зашла!</i>"
                    )
                    print(f"   🎯 ОТЧЕТ: ГОЛ ПОДТВЕРЖДЕН! {tracked['home']} - {tracked['away']} ({goals_home}:{goals_away})")
                    send_signal(msg)
                    del tracked_matches[m_id]
                    continue

        # --- СЛУЧАЙ 2: ГОЛОВ НЕТ (ИЛИ ГОЛ БЫЛ ОТМЕНЕН СУДЬЯМИ!) ---
        else:
            if tracked['goal_detected_time'] is not None:
                print(f"   🚫 [ОТМЕНА ГОЛА!] В матче {tracked['home']} - {tracked['away']} судьи отменили шайбу! Счет вернулся на {goals_home}:{goals_away}. Продолжаем слежку!")
                tracked['goal_detected_time'] = None
                tracked['confirm_cycles'] = 0

            if is_2nd_break or is_3rd_or_later:
                msg = (
                    f"❌ <b>ПРОМАХ (МИНУС)</b> ❌\n\n"
                    f"🏆 <b>Лига:</b> {escape_html(tracked['league'])}\n"
                    f"🏒 <b>Матч:</b> {escape_html(tracked['home'])} - {escape_html(tracked['away'])}\n"
                    f"🛑 <b>Итог:</b> Второй период засушили.\n"
                    f"📉 <b>Счет остался:</b> {goals_home}:{goals_away}"
                )
                print(f"   ☠️ ОТЧЕТ: МИНУС. {tracked['home']} - {tracked['away']} ({goals_home}:{goals_away})")
                send_signal(msg)
                del tracked_matches[m_id]
                continue


# ==================================================
# 🔄 5. ГЛАВНЫЙ АВТОМАТИЧЕСКИЙ СКАНЕР
# ==================================================
def auto_scanner():
    print("--- 🎯 БОЕВОЙ СНАЙПЕР: ВЕРОЯТНОСТИ + ЗАЩИТА ОТ ОТМЕНЫ ГОЛА (VAR) ---", flush=True)
    print(f"✅ Всего лиг на радаре: {len(WHITELIST)}")
    print(f"✅ Минимальный порог вероятности гола: {STRATEGY_MIN_PROBABILITY}%")
    
    api_headers = None
    api_domain = None
    
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True, 
            args=['--no-sandbox', '--disable-dev-shm-usage', '--disable-blink-features=AutomationControlled']
        )
        context = browser.new_context(
            viewport={'width': 1920, 'height': 1080},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        )
        page = context.new_page()

        def token_handler(request):
            nonlocal api_headers, api_domain
            if not api_headers and "flashscore.ninja" in request.url and "x-fsign" in request.headers:
                match = re.search(r"(https://[a-zA-Z0-9.-]+\.flashscore\.ninja)", request.url)
                if match: 
                    api_domain = match.group(1)
                    api_headers = {
                        "x-fsign": request.headers["x-fsign"],
                        "X-Requested-With": "XMLHttpRequest",
                        "Referer": "https://www.flashscore.com/",
                        "Cache-Control": "no-cache"
                    }
                    print("🔑 API-Токен захвачен! Доступ к стате и базе открыт.", flush=True)

        page.on("request", token_handler)
        page.goto("https://www.flashscore.com/hockey/", timeout=60000)
        
        cycle = 1
        while True:
            try:
                if not api_headers:
                    time.sleep(5)
                    continue

                print(f"\n🔄 [Скан {cycle}] Радар крутится... | 🎯 В слежке (VAR-контроль): {len(tracked_matches)}", flush=True)

                page.evaluate(r'''() => {
                    let liveTab = Array.from(document.querySelectorAll('.filters__tab')).find(el => el.textContent.includes('LIVE'));
                    if (liveTab) liveTab.click();
                    setTimeout(() => window.scrollTo(0, document.body.scrollHeight), 500);
                }''')
                time.sleep(2)

                live_matches = page.evaluate(r'''() => {
                    let matches = [];
                    let elements = document.querySelectorAll('[id^="g_4_"]');
                    for (let el of elements) {
                        let stageNode = el.querySelector('[class*="stage--block"]');
                        if(!stageNode) continue;
                        
                        let currentLeague = "Unknown";
                        let prev = el.previousElementSibling;
                        while (prev && prev.id && prev.id.startsWith('g_4_')) {
                            prev = prev.previousElementSibling;
                        }
                        if (prev) {
                            let titleAttr = prev.getAttribute('title');
                            if (titleAttr && titleAttr.includes(':')) {
                                currentLeague = titleAttr;
                            } else {
                                let raw = prev.innerHTML.replace(/<svg[^>]*>.*?<\/svg>/gi, '').replace(/<[^>]+>/g, '|');
                                let parts = raw.split('|').map(s => s.trim()).filter(s => s.length > 1);
                                if (parts.length >= 2) currentLeague = parts[0] + ": " + parts[1];
                                else if (parts.length === 1) currentLeague = parts[0];
                                else currentLeague = prev.textContent.trim().replace(/\n/g, ': ');
                            }
                        }

                        matches.push({
                            id: el.id.split('_').pop(), 
                            league: currentLeague,
                            home: el.querySelector('[class*="participant--home"]')?.textContent.trim() || "Team 1",
                            away: el.querySelector('[class*="participant--away"]')?.textContent.trim() || "Team 2",
                            scoreHome: (el.querySelector('[class*="score--home"]')?.textContent || "").match(/\d+/)?.[0] || "0",
                            scoreAway: (el.querySelector('[class*="score--away"]')?.textContent || "").match(/\d+/)?.[0] || "0",
                            time: stageNode.textContent.toLowerCase().replace(/\n/g, ' ').trim()
                        });
                    }
                    return matches;
                }''')

                live_matches_dict = {m['id']: m for m in live_matches}

                if tracked_matches:
                    process_tracked_matches(live_matches_dict, context, api_domain, api_headers)

                for m in live_matches:
                    m_id = m['id']
                    if m_id in processed_matches or m_id in tracked_matches:
                        continue
                        
                    matched_league = check_league_match(m['league'].lower())
                    if not matched_league:
                        continue
                        
                    m['beautiful_league'] = matched_league
                    stageText = m['time']
                    total_goals = int(m['scoreHome']) + int(m['scoreAway'])
                    
                    is_1st_break = any(x in stageText for x in ['перерыв', 'break', 'pause', 'intermission', 'rust']) and not any(x in stageText for x in ['2nd', '2-й', '3rd', '3-й', '2.', '3.'])

                    if is_1st_break:
                        if total_goals > STRATEGY_MAX_GOALS:
                            continue

                        stat_url = f"{api_domain}/2/x/feed/df_st_1_{m_id}"
                        stat_resp = context.request.get(stat_url, headers=api_headers)
                        stat_data = stat_resp.text()

                        if re.search(r"(2nd Period|2-й период|2\. Period)", stat_data, re.IGNORECASE):
                            continue

                        sh = re.search(r"SG÷(?:Shots on Goal|Shots|Броски в створ|Броски)¬SH÷(\d+)¬SI÷(\d+)", stat_data, re.IGNORECASE)
                        if not sh: 
                            continue
                            
                        shots_home, shots_away = int(sh.group(1)), int(sh.group(2))
                        total_shots = shots_home + shots_away
                        
                        pm = re.search(r"SG÷(?:PIM|Penalty Minutes|Штрафное время|Штраф)¬SH÷(\d+)¬SI÷(\d+)", stat_data, re.IGNORECASE)
                        pen = re.search(r"SG÷(?:Penalties|2-min Penalties|2-х минутные удаления|Удаления)¬SH÷(\d+)¬SI÷(\d+)", stat_data, re.IGNORECASE)
                        
                        pm_home, pm_away = 0, 0
                        if pm:
                            pm_home, pm_away = int(pm.group(1)), int(pm.group(2))
                        elif pen:
                            pm_home, pm_away = int(pen.group(1)) * 2, int(pen.group(2)) * 2
                        total_pm = pm_home + pm_away

                        print(f"   📊 СТАТА | {m['home']} - {m['away']} | Броски: {total_shots}/{STRATEGY_MIN_SHOTS} | Штраф: {total_pm}м/{STRATEGY_MIN_PIM}м")

                        if total_shots >= STRATEGY_MIN_SHOTS and total_pm >= STRATEGY_MIN_PIM:
                            print(f"   🔥 КАНДИДАТ (Анализ Формы): {m['home']} - {m['away']}")
                            m['shots_home'], m['shots_away'], m['total_shots'] = shots_home, shots_away, total_shots
                            m['pm_home'], m['pm_away'], m['total_pm'] = pm_home, pm_away, total_pm
                            
                            analyze_and_send(m, context, page, api_domain, api_headers)
                            processed_matches.add(m_id)

            except Exception as e:
                print(f"🚨 Ошибка цикла сканирования: {e}", flush=True)
            
            cycle += 1
            time.sleep(SCAN_INTERVAL)

if __name__ == '__main__':
    print("🚀 Инициализация систем...")
    bot_thread = threading.Thread(target=bot.infinity_polling, daemon=True)
    bot_thread.start()
    print("✅ Бот готов! Запускаю главный радар...")
    try:
        auto_scanner()
    except KeyboardInterrupt:
        print("🛑 Скрипт остановлен.")
