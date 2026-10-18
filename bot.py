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
# Поддержка обоих вариантов названий переменных в Railway
TOKEN = os.environ.get('BOT_TOKEN') or os.environ.get('TELEGRAM_TOKEN')
ADMIN_ID = os.environ.get('ADMIN_ID')
CHANNEL_ID = os.environ.get('CHANNEL_ID')
WHITELIST_FILE = "whitelist.json"

if not TOKEN or not TOKEN.strip():
    print("❌ ОШИБКА: BOT_TOKEN / TELEGRAM_TOKEN пустой!")
    sys.exit(1)

TOKEN = TOKEN.strip()
bot = telebot.TeleBot(TOKEN)

# 🚨 ТРИГГЕРЫ ЛАЙВА 🚨
STRATEGY_MAX_GOALS = 1    
STRATEGY_MIN_SHOTS = 13   
STRATEGY_MIN_PIM = 4      

# ⚙️ НАСТРОЙКИ VAR-КОНТРОЛЯ И АРХИВА
VAR_CONFIRM_SECONDS = 120      # Сколько секунд ждать, чтобы убедиться, что гол не отменили (2 мин)
VAR_MIN_CYCLES = 3             # Минимум циклов проверки подряд с сохранением счета
SCAN_INTERVAL = 30             # Пауза между сканами радар-системы (30 сек для точного контроля)
FALLBACK_WITHOUT_H2H = True    # Если сайт не дал архив H2H — давать сигнал по лайв-стате (как старый бот)

processed_matches = set()      # Матчи, по которым уже был дан сигнал
tracked_matches = {}           # 🎯 БАЗА СЛЕЖКИ ЗА 2-М ПЕРИОДОМ И VAR-КОНТРОЛЯ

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
# 🕵️‍♂️ 2. ГИБРИДНЫЙ ДВИЖОК ИСТОРИИ H2H
# ==================================================
def check_history_hybrid(context, match_id, main_page, api_domain, api_headers):
    print(f"   🕵️‍♂️ Иду в архив H2H: {match_id}")
    past_ids = []

    # --- ПОПЫТКА 1: БЫСТРЫЙ СКРЫТЫЙ API (Поддержка тегов KP÷ и AA÷) ---
    try:
        urls = [
            f"{api_domain}/2/x/feed/df_hh_1_{match_id}",
            f"{api_domain}/2/x/feed/d_hh_{match_id}_en_1"
        ]
        for url in urls:
            resp = context.request.get(url, headers=api_headers)
            text = resp.text()
            ids = re.findall(r'(?:KP|AA)÷([a-zA-Z0-9]{8})', text)
            if not ids:
                ids = re.findall(r'"matchId":"([a-zA-Z0-9]{8})"', text)
            if ids:
                for i in ids:
                    if i != match_id and i not in past_ids:
                        past_ids.append(i)
                if past_ids:
                    print(f"   ⚡ API мгновенно отдал {len(past_ids)} прошлых матчей!")
                    break
    except Exception:
        pass

    # --- ПОПЫТКА 2: ОРГАНИЧЕСКИЙ КЛИК (Если API пустой) ---
    if not past_ids:
        print("   ⚠️ API не отдал историю. Включаю органический клик...")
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
            time.sleep(3)
            
            extracted_ids = match_page.evaluate(f'''() => {{
                let res = [];
                let links = document.querySelectorAll('a[href*="/match/"]');
                for(let l of links) {{
                    let m = l.href.match(/\\/match\\/([a-zA-Z0-9]{{8}})/);
                    if(m && m[1] !== "{match_id}") res.push(m[1]);
                }}
                return [...new Set(res)];
            }}''')
            
            if extracted_ids:
                for i in extracted_ids:
                    if i != match_id and i not in past_ids:
                        past_ids.append(i)
                print(f"   ✅ Органический клик нашел {len(past_ids)} матчей!")
                
            match_page.close()
        except Exception:
            try:
                if match_page: match_page.close()
            except:
                pass

    if not past_ids:
        print(f"   ⚠️ Архив H2H недоступен для {match_id}.")
        return None

    # --- РАСЧЕТ 2-ГО ПЕРИОДА ПО НАЙДЕННЫМ МАТЧАМ ---
    total_2nd_goals = 0
    valid_matches = 0

    for p_id in past_ids[:12]:
        try:
            url_det = f"{api_domain}/2/x/feed/dc_1_{p_id}"
            resp_det = context.request.get(url_det, headers=api_headers)
            text_det = resp_det.text()
            
            # Проверяем лигу, если она указана в пакете
            league_match = re.search(r"~ZA÷([^¬]+)", text_det)
            if league_match:
                if not check_league_match(league_match.group(1).lower()):
                    continue

            bc = re.search(r"¬BC÷(\d+)", text_det)
            bd = re.search(r"¬BD÷(\d+)", text_det)
            
            if bc and bd:
                total_2nd_goals += int(bc.group(1)) + int(bd.group(1))
                valid_matches += 1
        except Exception:
            continue

    if valid_matches == 0:
        return None
        
    avg_2nd_period = total_2nd_goals / valid_matches
    print(f"   📊 Средний тотал 2-го периода по H2H ({match_id}): {avg_2nd_period:.2f} (матчей: {valid_matches})")
    return avg_2nd_period


# ==================================================
# 🚀 3. ОТПРАВКА СИГНАЛА И ПОСТАНОВКА НА СЛЕЖКУ
# ==================================================
def analyze_and_send(m_data, context, main_page, api_domain, api_headers):
    m_id = m_data['id']
    avg_goals = check_history_hybrid(context, m_id, main_page, api_domain, api_headers)
    
    safe_league = escape_html(m_data['beautiful_league'])
    safe_home = escape_html(m_data['home'])
    safe_away = escape_html(m_data['away'])
    goals_home = int(m_data['scoreHome'])
    goals_away = int(m_data['scoreAway'])
    total_goals = goals_home + goals_away

    sh_h = m_data['shots_home']
    sh_a = m_data['shots_away']
    sh_total = m_data['total_shots']
    pm_h = m_data['pm_home']
    pm_a = m_data['pm_away']
    pm_total = m_data['total_pm']

    msg = None

    # Сценарий 1: История H2H успешно получена
    if avg_goals is not None:
        if avg_goals < 2.0:
            print(f"   🥶 Мертвая зона по H2H. Пропуск: {m_data['home']} - {m_data['away']} (Тотал 2-го: {avg_goals:.2f})")
            return
        elif 2.0 <= avg_goals <= 3.5:
            msg = (
                f"🟢 <b>ТБ 0.5 ВО 2-М ПЕРИОДЕ</b>\n\n"
                f"🏆 <b>Лига:</b> {safe_league}\n"
                f"🏒 <b>Матч:</b> {safe_home} - {safe_away}\n"
                f"📊 <b>Счет 1-го периода:</b> {goals_home}:{goals_away}\n"
                f"📈 <b>Средний тотал 2-го (H2H):</b> {avg_goals:.2f}\n"
                f"🎯 <b>Броски:</b> {sh_h}-{sh_a} (Всего: {sh_total}) | ⚖️ <b>Штраф:</b> {pm_h}-{pm_a} ({pm_total}м)\n\n"
                f"👁 <i>Матч взят под VAR-контроль 2-го периода!</i>\n"
                f"🔗 <a href='https://www.flashscore.com/match/{m_id}/#/match-summary/match-statistics/1'>Статистика матча</a>"
            )
        elif avg_goals > 3.5:
            msg = (
                f"💥 <b>МЯСОРУБКА! ТБ 0.5 / ТБ 1.5 ВО 2-М ПЕРИОДЕ</b> 💥\n\n"
                f"🏆 <b>Лига:</b> {safe_league}\n"
                f"🏒 <b>Матч:</b> {safe_home} - {safe_away}\n"
                f"📊 <b>Счет 1-го периода:</b> {goals_home}:{goals_away}\n"
                f"📈 <b>Средний тотал 2-го (H2H):</b> {avg_goals:.2f}\n"
                f"🎯 <b>Броски:</b> {sh_h}-{sh_a} (Всего: {sh_total}) | ⚖️ <b>Штраф:</b> {pm_h}-{pm_a} ({pm_total}м)\n\n"
                f"👁 <i>Матч взят под VAR-контроль 2-го периода!</i>\n"
                f"🔗 <a href='https://www.flashscore.com/match/{m_id}/#/match-summary/match-statistics/1'>Статистика матча</a>"
            )
    else:
        # Сценарий 2: Если H2H не загрузился, работаем как старый безотказный бот
        if not FALLBACK_WITHOUT_H2H:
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
        # Ставим матч на строгий контроль 2-го периода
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
    """Резервная проверка счета и 2-го периода напрямую через API (если матч пропал с экрана или нужен точный счет)"""
    try:
        url = f"{api_domain}/2/x/feed/dc_1_{m_id}"
        resp = context.request.get(url, headers=api_headers)
        data = resp.text()
        
        # BC и BD — голы именно во 2-м периоде
        bc = re.search(r"¬BC÷(\d+)", data)
        bd = re.search(r"¬BD÷(\d+)", data)
        p2_goals = (int(bc.group(1)) + int(bd.group(1))) if (bc and bd) else None
        
        # DE и DF — общий текущий счет матча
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

        # Получаем данные со страницы + сверяем с API
        api_h, api_a, p2_goals = fetch_api_match_state(context, m_id, api_domain, api_headers)

        if m:
            goals_home = int(m['scoreHome'])
            goals_away = int(m['scoreAway'])
            stageText = m['time']
        elif api_h is not None and api_a is not None:
            goals_home = api_h
            goals_away = api_a
            stageText = ""
        else:
            continue

        total_goals = goals_home + goals_away

        is_2nd_break = any(x in stageText for x in ['перерыв', 'break', 'pause', 'intermission', 'rust']) and any(x in stageText for x in ['2nd', '2-й', '2.'])
        is_3rd_or_later = any(x in stageText for x in ['3rd', '3-й', '3.', 'завершен', 'finished', 'конец', 'ft', 'ot', 'овертайм', 'буллиты', 'penalties'])

        # --- СЛУЧАЙ 1: НА ТАБЛО ЕСТЬ НОВЫЙ ГОЛ ---
        if total_goals > tracked['initial_goals']:
            # Если мы впервые увидели этот гол уже в 3-м периоде, а во 2-м периоде по API было 0 голов -> значит 2-й период засушили!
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

            # Если гол только что появился — включаем таймер VAR-проверки!
            if tracked['goal_detected_time'] is None:
                tracked['goal_detected_time'] = time.time()
                tracked['confirm_cycles'] = 1
                tracked['last_score_str'] = f"{goals_home}:{goals_away}"
                print(f"   ⏳ [VAR-КОНТРОЛЬ] Гол в матче {tracked['home']} - {tracked['away']} ({goals_home}:{goals_away})! Ждем {VAR_CONFIRM_SECONDS} сек, чтобы исключить отмену...")
                continue
            else:
                # Гол продолжает держаться на табло!
                tracked['confirm_cycles'] += 1
                elapsed = int(time.time() - tracked['goal_detected_time'])
                print(f"   ⏳ [VAR-КОНТРОЛЬ] Гол держится ({goals_home}:{goals_away}) | Прошло: {elapsed}с/{VAR_CONFIRM_SECONDS}с | Цикл: {tracked['confirm_cycles']}/{VAR_MIN_CYCLES}")

                # Гол официально засчитан, если прошло время карантина ИЛИ команды уже ушли на 2-й перерыв с этим голом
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
            # Если ранее был зафиксирован гол, а теперь счет вернулся обратно — ЭТО ОТМЕНА ГОЛА!
            if tracked['goal_detected_time'] is not None:
                print(f"   🚫 [ОТМЕНА ГОЛА!] В матче {tracked['home']} - {tracked['away']} судьи отменили шайбу! Счет вернулся на {goals_home}:{goals_away}. Продолжаем слежку!")
                tracked['goal_detected_time'] = None
                tracked['confirm_cycles'] = 0

            # Проверяем, не закончился ли 2-й период всухую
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
    print("--- 🎯 БОЕВОЙ СНАЙПЕР: ГИБРИД H2H + ЗАЩИТА ОТ ОТМЕНЫ ГОЛА (VAR) ---", flush=True)
    print(f"✅ Всего лиг на радаре: {len(WHITELIST)}")
    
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

                # Индексируем матчи по ID для быстрой проверки слежки
                live_matches_dict = {m['id']: m for m in live_matches}

                # 1. ПРОВЕРЯЕМ МАТЧИ В СЛЕЖКЕ (С ЗАЩИТОЙ ОТ ОТМЕНЫ ГОЛА)
                if tracked_matches:
                    process_tracked_matches(live_matches_dict, context, api_domain, api_headers)

                # 2. ИЩЕМ НОВЫЕ СИГНАЛЫ В 1-М ПЕРЕРЫВЕ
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

                        # Защита: убеждаемся, что 2-й период еще не начался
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
                            print(f"   🔥 КАНДИДАТ: {m['home']} - {m['away']}")
                            m['shots_home'] = shots_home
                            m['shots_away'] = shots_away
                            m['total_shots'] = total_shots
                            m['pm_home'] = pm_home
                            m['pm_away'] = pm_away
                            m['total_pm'] = total_pm
                            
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
