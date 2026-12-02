import telebot
import time
import os
import sys
import threading
import re
import json
import csv
import datetime
from playwright.sync_api import sync_playwright

# === FIREBASE ИМПОРТЫ ===
try:
    import firebase_admin
    from firebase_admin import credentials, firestore
except ImportError:
    firebase_admin = None
    firestore = None
    print("⚠️ Библиотека firebase-admin не установлена!")

# ==========================================
# ⚙️ 1. НАСТРОЙКИ, ТОКЕНЫ И ТРИГГЕРЫ ⚙️
# ==========================================
TOKEN = os.environ.get('BOT_TOKEN') or os.environ.get('TELEGRAM_TOKEN')
CHANNEL_ID = os.environ.get('CHANNEL_ID')
WHITELIST_FILE = "whitelist.json"
STATS_FILE = "hockey_stats.csv"
FIREBASE_KEY_PATH = "firebase_key.json" 

if not TOKEN or not TOKEN.strip():
    print("❌ ОШИБКА: BOT_TOKEN / TELEGRAM_TOKEN пустой!")
    sys.exit(1)

TOKEN = TOKEN.strip()
bot = telebot.TeleBot(TOKEN)

# --- ИНИЦИАЛИЗАЦИЯ БАЗЫ ДАННЫХ FIREBASE ---
db = None
if firebase_admin and os.path.exists(FIREBASE_KEY_PATH):
    try:
        cred = credentials.Certificate(FIREBASE_KEY_PATH)
        firebase_admin.initialize_app(cred)
        db = firestore.client()
        print("✅ БАЗА ДАННЫХ FIREBASE УСПЕШНО ПОДКЛЮЧЕНА!")
    except Exception as e:
        print(f"❌ Ошибка подключения к Firebase: {e}")
else:
    print("⚠️ Файл firebase_key.json не найден. Сигналы в облако отправляться не будут (только Telegram).")

STRATEGY_MAX_GOALS = 1          
STRATEGY_MIN_SHOTS = 13         
STRATEGY_MIN_PIM = 4            
STRATEGY_MIN_PROBABILITY = 70   

VAR_CONFIRM_SECONDS = 120       
VAR_MIN_CYCLES = 3              
SCAN_INTERVAL = 30              
FALLBACK_WITHOUT_HISTORY = True 

processed_matches = set()
tracked_matches = {}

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
                leagues.update(json.load(f))
        except Exception: pass
    return leagues

WHITELIST = load_whitelist()

def escape_html(text):
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def check_league_match(league_str_lower):
    for wl_league in WHITELIST:
        base_league = wl_league.split(" - ")[0].strip().lower()
        parts = [p.strip() for p in base_league.split(':')]
        if len(parts) >= 2:
            if ((parts[0] in league_str_lower) or (parts[0] == "czech republic" and "czechia" in league_str_lower)) and \
               ((parts[-1] in league_str_lower) or (parts[-1] == "ehl" and "elitehockey" in league_str_lower) or (parts[-1] == "del" and "deutsche" in league_str_lower)):
                return wl_league
        elif base_league in league_str_lower:
            return wl_league
    return None

def send_signal(message_text):
    if not CHANNEL_ID:
        return
    try:
        bot.send_message(CHANNEL_ID, message_text, parse_mode="HTML", disable_web_page_preview=True)
    except Exception as e:
        print(f"   ❌ Ошибка отправки в TG: {e}")

# ==================================================
# ☁️ 1.2 ОТПРАВКА СИГНАЛОВ В FIREBASE ДЛЯ ПРИЛОЖЕНИЯ
# ==================================================
def push_to_firebase(m_id, status, data):
    if not db: return
    try:
        doc_ref = db.collection('hockey_signals').document(str(m_id))
        payload = {
            'match_id': m_id,
            'league': data.get('league', 'Unknown'),
            'home': data.get('home', 'Team 1'),
            'away': data.get('away', 'Team 2'),
            'score': data.get('score', '0:0'),
            'probability': data.get('prob', 'Лайв-стата'),
            'shots': data.get('shots', '0'),
            'pim': data.get('pim', '0'),
            'status': status, 
            'goal_time': data.get('goal_time', '-'),
            'timestamp': firestore.SERVER_TIMESTAMP
        }
        doc_ref.set(payload, merge=True)
        print(f"   ☁️ Сигнал [{status}] успешно улетел в облако Firebase!")
    except Exception as e:
        print(f"   ❌ Ошибка отправки в Firebase: {e}")

def save_stat_to_csv(data):
    file_exists = os.path.isfile(STATS_FILE)
    try:
        with open(STATS_FILE, 'a', newline='', encoding='utf-8-sig') as f:
            writer = csv.writer(f, delimiter=';') 
            if not file_exists:
                writer.writerow(['Дата', 'Лига', 'Хозяева', 'Гости', 'Вероятность (%)', 'Счет (Сигнал)', 'Броски', 'Штраф', 'Итог 2-го периода', 'Тайминг гола'])
            
            writer.writerow([
                datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                data.get('league', 'Unknown'),
                data.get('home', 'Team1'),
                data.get('away', 'Team2'),
                data.get('prob', 'Лайв-стата'),
                data.get('score', '0:0'),
                data.get('shots', '0'),
                data.get('pim', '0'),
                data.get('result', ''),
                data.get('goal_time', '-')
            ])
    except Exception: pass

# ==================================================
# 🧠 2. АНАЛИТИЧЕСКОЕ ЯДРО (ВЕРОЯТНОСТЬ ГОЛА)
# ==================================================
def get_p2_hits(ids, context, api_domain, api_headers):
    hits, valid = 0, 0
    for p_id in ids:
        try:
            url_det = f"{api_domain}/2/x/feed/dc_1_{p_id}"
            resp_det = context.request.get(url_det, headers=api_headers)
            text_det = resp_det.text()
            bc = re.search(r"¬BC÷(\d+)", text_det)
            bd = re.search(r"¬BD÷(\d+)", text_det)
            if bc and bd:
                if int(bc.group(1)) + int(bd.group(1)) > 0:
                    hits += 1
                valid += 1
        except: continue
    return hits, valid

def check_recent_form_probability(context, match_id, main_page, api_domain, api_headers):
    home_ids, away_ids = [], []
    try:
        urls = [f"{api_domain}/2/x/feed/d_hh_{match_id}_en_1", f"{api_domain}/2/x/feed/df_hh_1_{match_id}"]
        text = ""
        for url in urls:
            resp = context.request.get(url, headers=api_headers)
            text = resp.text()
            if "~TC÷1" in text and "~TC÷2" in text: break
                
        if "~TC÷1" in text and "~TC÷2" in text:
            tc1 = text.find("~TC÷1")
            tc2 = text.find("~TC÷2")
            tc3 = text.find("~TC÷3")
            home_block = text[tc1:tc2]
            away_block = text[tc2:tc3] if tc3 != -1 else text[tc2:]
            
            h_raw = re.findall(r'(?:KP|AA)÷([a-zA-Z0-9]{8})', home_block)
            a_raw = re.findall(r'(?:KP|AA)÷([a-zA-Z0-9]{8})', away_block)
            
            home_ids = list(dict.fromkeys([i for i in h_raw if i != match_id]))[:10]
            away_ids = list(dict.fromkeys([i for i in a_raw if i != match_id]))[:10]
    except: pass

    if not home_ids or not away_ids:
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
                    for(let t of tabs) { if(t.innerText && (t.innerText.includes('H2H') || t.innerText.includes('Очные'))) { t.click(); break; } }
                }
            }''')
            time.sleep(3.5)
            data = match_page.evaluate(f'''() => {{
                let hIds = [], aIds = [];
                let sections = document.querySelectorAll('.h2h__section');
                if(sections.length >= 2) {{
                    sections[0].querySelectorAll('a[href*="/match/"]').forEach(l => {{ let m = l.href.match(/\\/match\\/([a-zA-Z0-9]{{8}})/); if(m && m[1]!=="{match_id}") hIds.push(m[1]); }});
                    sections[1].querySelectorAll('a[href*="/match/"]').forEach(l => {{ let m = l.href.match(/\\/match\\/([a-zA-Z0-9]{{8}})/); if(m && m[1]!=="{match_id}") aIds.push(m[1]); }});
                }}
                return {{home: [...new Set(hIds)].slice(0,10), away: [...new Set(aIds)].slice(0,10)}};
            }}''')
            home_ids, away_ids = data['home'], data['away']
            match_page.close()
        except:
            try:
                if match_page: match_page.close()
            except: pass

    if not home_ids or not away_ids: return None, None, None, None, None

    home_hits, home_valid = get_p2_hits(home_ids, context, api_domain, api_headers)
    away_hits, away_valid = get_p2_hits(away_ids, context, api_domain, api_headers)

    if home_valid == 0 or away_valid == 0: return None, None, None, None, None

    home_prob = (home_hits / home_valid) * 100
    away_prob = (away_hits / away_valid) * 100
    avg_prob = (home_prob + away_prob) / 2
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
    goals_home, goals_away = int(m_data['scoreHome']), int(m_data['scoreAway'])
    total_goals = goals_home + goals_away
    sh_h, sh_a, sh_total = m_data['shots_home'], m_data['shots_away'], m_data['total_shots']
    pm_h, pm_a, pm_total = m_data['pm_home'], m_data['pm_away'], m_data['total_pm']

    msg = None
    prob_str_for_db = "Лайв-стата"

    bet_instruction = (
        f"💸 <b>ИНСТРУКЦИЯ ПО СТАВКЕ (Дробим флэт):</b>\n"
        f"1️⃣ <b>Шаг 1:</b> Ставим 2% от банка на «Гол до 30-й минуты».\n"
        f"2️⃣ <b>Шаг 2:</b> Если до 30-й минуты по нулям, ставим 4% на «ТБ 0.5 во 2-м периоде» на оставшееся время.\n\n"
    )

    if avg_prob is not None:
        if avg_prob < STRATEGY_MIN_PROBABILITY:
            print(f"   🥶 Отмена! Вероятность гола: {avg_prob:.1f}%")
            return
        prob_str_for_db = f"{avg_prob:.1f}"
        msg = (
            f"🔥 <b>ИДЕАЛЬНАЯ ПУШКА НА 2-Й ПЕРИОД!</b> 🔥\n\n"
            f"🏆 <b>Лига:</b> {safe_league}\n"
            f"🏒 <b>Матч:</b> {safe_home} - {safe_away}\n"
            f"📊 <b>Счет 1-го периода:</b> {goals_home}:{goals_away}\n\n"
            f"📈 <b>ВЕРОЯТНОСТЬ ГОЛА: {avg_prob:.1f}%</b>\n"
            f"🎯 <b>Броски:</b> {sh_h}-{sh_a} (Всего: {sh_total}) | ⚖️ <b>Штраф:</b> {pm_total}м\n\n"
            f"{bet_instruction}"
            f"👁 <i>Матч взят под VAR-контроль 2-го периода!</i>"
        )
    else:
        if not FALLBACK_WITHOUT_HISTORY: return
        msg = (
            f"🔥 <b>ИДЕАЛЬНАЯ ПУШКА НА 2-Й ПЕРИОД!</b> 🔥\n\n"
            f"🏆 <b>Лига:</b> {safe_league}\n"
            f"🏒 <b>Матч:</b> {safe_home} - {safe_away}\n"
            f"📊 <b>Счет:</b> {goals_home}:{goals_away}\n\n"
            f"🎯 <b>Броски в створ:</b> {sh_h} - {sh_a} (Всего {sh_total})\n"
            f"⚖️ <b>Штрафное время:</b> {pm_h} - {pm_a} мин. (Всего {pm_total}м)\n\n"
            f"{bet_instruction}"
            f"👁 <i>Матч взят под наблюдение. Ждем шайбу!</i>"
        )

    if msg:
        send_signal(msg)
        tracked_matches[m_id] = {
            'home': m_data['home'],
            'away': m_data['away'],
            'league': m_data['beautiful_league'],
            'prob': prob_str_for_db,
            'score': f"{goals_home}:{goals_away}",
            'shots': str(sh_total),
            'pim': str(pm_total),
            'initial_goals': total_goals,
            'goal_detected_time': None,
            'goal_stage_text': None,
            'confirm_cycles': 0,
            'added_ts': time.time(),
            'seen_2nd_period': False
        }
        print(f"   🎯 ВЗЯТ НА СЛЕЖКУ: {m_data['home']} - {m_data['away']}")
        push_to_firebase(m_id, "ACTIVE", tracked_matches[m_id])

# ==================================================
# 🛡 4. МОДУЛЬ КОНТРОЛЯ 2-ГО ПЕРИОДА (ЗАЩИТА ОТ VAR + ТАЙМИНГ)
# ==================================================
def fetch_api_match_state(context, m_id, api_domain, api_headers):
    try:
        url = f"{api_domain}/2/x/feed/dc_1_{m_id}"
        data = context.request.get(url, headers=api_headers).text()
        bc, bd = re.search(r"¬BC÷(\d+)", data), re.search(r"¬BD÷(\d+)", data)
        p2_goals = (int(bc.group(1)) + int(bd.group(1))) if (bc and bd) else None
        de, df = re.search(r"¬DE÷(\d+)", data), re.search(r"¬DF÷(\d+)", data)
        return (int(de.group(1)) if de else None), (int(df.group(1)) if df else None), p2_goals
    except: return None, None, None

def process_tracked_matches(live_matches_dict, context, api_domain, api_headers):
    for m_id in list(tracked_matches.keys()):
        tracked = tracked_matches[m_id]
        m = live_matches_dict.get(m_id)
        api_h, api_a, p2_goals = fetch_api_match_state(context, m_id, api_domain, api_headers)

        if m:
            goals_home, goals_away, stageText = int(m['scoreHome']), int(m['scoreAway']), m['time']
        elif api_h is not None and api_a is not None:
            goals_home, goals_away, stageText = api_h, api_a, "завершен"
        else:
            if time.time() - tracked.get('added_ts', time.time()) > 7200:
                del tracked_matches[m_id]
            continue

        total_goals = goals_home + goals_away

        if any(x in stageText for x in ['2nd', '2-й', '2.']):
            tracked['seen_2nd_period'] = True
            
        is_break = any(x in stageText for x in ['перерыв', 'break', 'pause', 'intermission', 'rust'])
        is_2nd_break = is_break and tracked.get('seen_2nd_period', False)
        is_3rd_or_later = any(x in stageText for x in ['3rd', '3-й', '3.', 'завершен', 'finished', 'конец', 'ft', 'ot', 'овертайм', 'буллиты', 'penalties'])

        # --- СЛУЧАЙ 1: НА ТАБЛО ЕСТЬ НОВЫЙ ГОЛ ---
        if total_goals > tracked['initial_goals']:
            if (is_3rd_or_later or is_2nd_break) and tracked['goal_detected_time'] is None and (p2_goals is not None and p2_goals == 0):
                msg = (f"❌ <b>ПРОМАХ (МИНУС)</b> ❌\n\n🏆 <b>Лига:</b> {escape_html(tracked['league'])}\n"
                       f"🏒 <b>Матч:</b> {escape_html(tracked['home'])} - {escape_html(tracked['away'])}\n"
                       f"🛑 <b>Итог:</b> 2-й период засушили.\n📉 <b>Текущий счет:</b> {goals_home}:{goals_away}")
                send_signal(msg)
                
                tracked['result'] = "❌ МИНУС"
                tracked['goal_time'] = "В 3-м периоде"
                save_stat_to_csv(tracked)
                push_to_firebase(m_id, "LOSS", tracked) 
                del tracked_matches[m_id]
                continue

            if tracked['goal_detected_time'] is None:
                tracked['goal_detected_time'] = time.time()
                tracked['confirm_cycles'] = 1
                tracked['goal_stage_text'] = stageText 
                print(f"   ⏳ [VAR-КОНТРОЛЬ] Гол ({goals_home}:{goals_away})! Ждем {VAR_CONFIRM_SECONDS} сек...")
                continue
            else:
                tracked['confirm_cycles'] += 1
                elapsed = int(time.time() - tracked['goal_detected_time'])
                print(f"   ⏳ [VAR-КОНТРОЛЬ] Гол держится | Прошло: {elapsed}с | Цикл: {tracked['confirm_cycles']}/{VAR_MIN_CYCLES}")

                if (elapsed >= VAR_CONFIRM_SECONDS and tracked['confirm_cycles'] >= VAR_MIN_CYCLES) or is_2nd_break or is_3rd_or_later:
                    goal_time_display = tracked['goal_stage_text'] if tracked['goal_stage_text'] else "Во 2-м периоде"
                    msg = (
                        f"✅ <b>ЦЕЛЬ ПОРАЖЕНА! (ГОЛ ВО 2-М ПЕРИОДЕ ПОДТВЕРЖДЕН)</b> ✅\n\n"
                        f"🏆 <b>Лига:</b> {escape_html(tracked['league'])}\n"
                        f"🏒 <b>Матч:</b> {escape_html(tracked['home'])} - {escape_html(tracked['away'])}\n"
                        f"🥅 <b>Счет стал:</b> {goals_home}:{goals_away} (Проверка VAR пройдена ✔️)\n"
                        f"⏱ <b>Тайминг гола:</b> ~ {goal_time_display}\n\n"
                        f"💸 <i>Ставка официально зашла!</i>"
                    )
                    send_signal(msg)
                    
                    tracked['result'] = "✅ ПЛЮС"
                    tracked['goal_time'] = goal_time_display
                    save_stat_to_csv(tracked)
                    push_to_firebase(m_id, "WIN", tracked) 
                    del tracked_matches[m_id]
                    continue

        # --- СЛУЧАЙ 2: ГОЛОВ НЕТ (ИЛИ ОТМЕНА VAR) ---
        else:
            if tracked['goal_detected_time'] is not None:
                print(f"   🚫 [ОТМЕНА ГОЛА VAR!] Судьи отменили шайбу. Счет вернулся на {goals_home}:{goals_away}. Слежка продолжается!")
                tracked['goal_detected_time'] = None
                tracked['confirm_cycles'] = 0
                tracked['goal_stage_text'] = None

            if is_2nd_break or is_3rd_or_later:
                msg = (f"❌ <b>ПРОМАХ (МИНУС)</b> ❌\n\n🏆 <b>Лига:</b> {escape_html(tracked['league'])}\n"
                       f"🏒 <b>Матч:</b> {escape_html(tracked['home'])} - {escape_html(tracked['away'])}\n"
                       f"🛑 <b>Итог:</b> Второй период засушили.\n📉 <b>Счет остался:</b> {goals_home}:{goals_away}")
                send_signal(msg)
                
                tracked['result'] = "❌ МИНУС"
                tracked['goal_time'] = "Сухарь"
                save_stat_to_csv(tracked)
                push_to_firebase(m_id, "LOSS", tracked) 
                del tracked_matches[m_id]
                continue

# ==================================================
# 🔄 5. ГЛАВНЫЙ АВТОМАТИЧЕСКИЙ СКАНЕР
# ==================================================
def auto_scanner():
    print("--- 🎯 БОЕВОЙ СНАЙПЕР: ИНТЕГРАЦИЯ С FIREBASE ---", flush=True)
    
    api_headers, api_domain = None, None
    
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=['--no-sandbox', '--disable-dev-shm-usage', '--disable-blink-features=AutomationControlled'])
        context = browser.new_context(viewport={'width': 1920, 'height': 1080}, user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/122.0.0.0 Safari/537.36")
        page = context.new_page()

        def token_handler(request):
            nonlocal api_headers, api_domain
            if not api_headers and "flashscore.ninja" in request.url and "x-fsign" in request.headers:
                match = re.search(r"(https://[a-zA-Z0-9.-]+\.flashscore\.ninja)", request.url)
                if match: 
                    api_domain = match.group(1)
                    api_headers = {"x-fsign": request.headers["x-fsign"], "X-Requested-With": "XMLHttpRequest", "Referer": "https://www.flashscore.com/", "Cache-Control": "no-cache"}

        page.on("request", token_handler)
        page.goto("https://www.flashscore.com/hockey/", timeout=60000)
        
        cycle = 1
        while True:
            try:
                if not api_headers:
                    time.sleep(5)
                    continue

                print(f"\n🔄 [Скан {cycle}] Радар... | 🎯 В слежке (VAR-контроль): {len(tracked_matches)}", flush=True)

                page.evaluate(r'''() => { let liveTab = Array.from(document.querySelectorAll('.filters__tab')).find(el => el.textContent.includes('LIVE')); if (liveTab) liveTab.click(); setTimeout(() => window.scrollTo(0, document.body.scrollHeight), 500); }''')
                time.sleep(2)

                live_matches = page.evaluate(r'''() => {
                    let matches = [];
                    for (let el of document.querySelectorAll('[id^="g_4_"]')) {
                        let stageNode = el.querySelector('[class*="stage--block"]');
                        if(!stageNode) continue;
                        
                        let currentLeague = "Unknown";
                        let prev = el.previousElementSibling;
                        while (prev && prev.id && prev.id.startsWith('g_4_')) prev = prev.previousElementSibling;
                        if (prev) {
                            let titleAttr = prev.getAttribute('title');
                            if (titleAttr && titleAttr.includes(':')) currentLeague = titleAttr;
                            else {
                                let raw = prev.innerHTML.replace(/<svg[^>]*>.*?<\/svg>/gi, '').replace(/<[^>]+>/g, '|');
                                let parts = raw.split('|').map(s => s.trim()).filter(s => s.length > 1);
                                currentLeague = parts.length >= 2 ? parts[0] + ": " + parts[1] : (parts.length === 1 ? parts[0] : prev.textContent.trim().replace(/\n/g, ': '));
                            }
                        }
                        matches.push({
                            id: el.id.split('_').pop(), league: currentLeague,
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
                if tracked_matches: process_tracked_matches(live_matches_dict, context, api_domain, api_headers)

                for m in live_matches:
                    m_id = m['id']
                    if m_id in processed_matches or m_id in tracked_matches: continue
                        
                    matched_league = check_league_match(m['league'].lower())
                    if not matched_league: continue
                        
                    m['beautiful_league'] = matched_league
                    stageText = m['time']
                    total_goals = int(m['scoreHome']) + int(m['scoreAway'])
                    is_1st_break = any(x in stageText for x in ['перерыв', 'break', 'pause', 'intermission']) and not any(x in stageText for x in ['2nd', '2-й', '3rd', '3-й', '2.', '3.'])

                    if is_1st_break and total_goals <= STRATEGY_MAX_GOALS:
                        stat_url = f"{api_domain}/2/x/feed/df_st_1_{m_id}"
                        stat_data = context.request.get(stat_url, headers=api_headers).text()
                        if re.search(r"(2nd Period|2-й период|2\. Period)", stat_data, re.IGNORECASE): continue

                        sh = re.search(r"SG÷(?:Shots on Goal|Shots|Броски в створ|Броски)¬SH÷(\d+)¬SI÷(\d+)", stat_data, re.IGNORECASE)
                        shots_home, shots_away = (int(sh.group(1)), int(sh.group(2))) if sh else (0, 0)
                        total_shots = shots_home + shots_away
                        
                        pm = re.search(r"SG÷(?:PIM|Penalty Minutes|Штрафное время|Штраф)¬SH÷(\d+)¬SI÷(\d+)", stat_data, re.IGNORECASE)
                        pen = re.search(r"SG÷(?:Penalties|2-min Penalties|2-х минутные удаления|Удаления)¬SH÷(\d+)¬SI÷(\d+)", stat_data, re.IGNORECASE)
                        if pm: pm_home, pm_away = int(pm.group(1)), int(pm.group(2))
                        elif pen: pm_home, pm_away = int(pen.group(1)) * 2, int(pen.group(2)) * 2
                        else: pm_home, pm_away = 0, 0
                        total_pm = pm_home + pm_away

                        has_live_stats = (total_shots > 0 or total_pm > 0)
                        if has_live_stats:
                            if total_shots < STRATEGY_MIN_SHOTS or total_pm < STRATEGY_MIN_PIM: continue

                        m['shots_home'], m['shots_away'], m['total_shots'] = shots_home, shots_away, (total_shots if has_live_stats else "Нет данных")
                        m['pm_home'], m['pm_away'], m['total_pm'] = pm_home, pm_away, (total_pm if has_live_stats else "Нет данных")
                        
                        analyze_and_send(m, context, page, api_domain, api_headers)
                        processed_matches.add(m_id)

            except Exception as e: print(f"🚨 Ошибка: {e}", flush=True)
            cycle += 1
            time.sleep(SCAN_INTERVAL)

if __name__ == '__main__':
    threading.Thread(target=bot.infinity_polling, daemon=True).start()
    try: auto_scanner()
    except KeyboardInterrupt: print("🛑 Скрипт остановлен.")
