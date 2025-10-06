#!/usr/bin/env python3
# main.py — Messias Bac Bo (real-time scraping, todas as estratégias, gale até 2, stats 24h, delete msgs)
# Recomendado: pip install requests beautifulsoup4 lxml

import time
import requests
import json
import threading
import re
import traceback
from bs4 import BeautifulSoup
from collections import deque, Counter
from datetime import datetime, timedelta

# -----------------------
# CONFIGURAÇÕES (edita se quiser)
# -----------------------
TELEGRAM_TOKEN = "7720885033:AAF9w7ghXNgFZJ_KvEzw8TTyg2qewx75p9E"
CHAT_ID = "-1002776074577"
SOURCE_URL = "https://casinoscores.com/bac-bo/"
CHECK_INTERVAL = 6        # segundos entre checagens
DELETE_AFTER = 60         # apagar mensagens análise/gale/stats após 60s
HISTORY_MAX = 400
EVENTS_FILE = "events_24h.json"

# -----------------------
# ESTADO
# -----------------------
HISTORY = deque(maxlen=HISTORY_MAX)  # valores 'P','B','T' (P=Player/Azul, B=Banker/Vermelho, T=Tie/Empate)
ACTIVE_PLAN = None  # dict: {sugestao:'P'/'B'/'T', padrao:str, gale:int, analysis_mid:int, signal_mid:int}
last_head = None
events = []  # lista de {"ts": iso, "outcome": "win"/"loss"/"tie", "padrao": str, "sugestao": str, "gale": int}

# -----------------------
# Persistência (24h)
# -----------------------
def load_events():
    global events
    try:
        with open(EVENTS_FILE, "r", encoding="utf-8") as f:
            events = json.load(f)
    except Exception:
        events = []
    prune_events()
    return events

def save_events():
    try:
        with open(EVENTS_FILE, "w", encoding="utf-8") as f:
            json.dump(events, f)
    except Exception:
        pass

def prune_events():
    global events
    cutoff = datetime.utcnow() - timedelta(hours=24)
    events = [e for e in events if datetime.fromisoformat(e["ts"]) >= cutoff]
    save_events()

def append_event(outcome, padrao, sugestao, gale):
    events.append({
        "ts": datetime.utcnow().isoformat(),
        "outcome": outcome,
        "padrao": padrao,
        "sugestao": sugestao,
        "gale": gale
    })
    prune_events()

# -----------------------
# Telegram helpers
# -----------------------
def telegram_send(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        r = requests.post(url, data={"chat_id": CHAT_ID, "text": text}, timeout=12)
        if r.status_code == 200:
            return r.json().get("result", {}).get("message_id")
        else:
            print("Telegram send error:", r.status_code, r.text)
    except Exception as e:
        print("Exception telegram_send:", e)
    return None

def telegram_delete(message_id):
    if not message_id:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/deleteMessage"
    try:
        r = requests.post(url, data={"chat_id": CHAT_ID, "message_id": message_id}, timeout=8)
        if r.status_code == 200:
            return True
        else:
            print("Telegram delete error:", r.status_code, r.text)
    except Exception as e:
        print("Exception telegram_delete:", e)
    return False

def schedule_delete(msg_ids, delay=DELETE_AFTER):
    def job():
        time.sleep(delay)
        for mid in msg_ids:
            if mid:
                try:
                    telegram_delete(mid)
                except Exception:
                    pass
    t = threading.Thread(target=job, daemon=True)
    t.start()

# -----------------------
# Logging
# -----------------------
def log(s):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {s}")

# -----------------------
# HTML parsing robusto
# -----------------------
def parse_html_safe(html_text):
    try:
        return BeautifulSoup(html_text, "lxml")
    except Exception:
        return BeautifulSoup(html_text, "html.parser")

def _norm_label(txt):
    if not txt:
        return None
    t = re.sub(r'[\n\r\t]', ' ', txt).strip().lower()
    # check for keywords (both english and pt/br)
    if re.search(r'\bplayer\b|^p[:\s]|azul|blue', t):
        return 'P'
    if re.search(r'\bbanker\b|^b[:\s]|vermelh|red', t):
        return 'B'
    if re.search(r'\btie\b|empate|draw|^t[:\s]', t):
        return 'T'
    return None

def extract_results_from_html(html_text):
    """
    Heurística para extrair histórico do site.
    Retorna lista deduplicada (mais antigo -> mais recente) de 'P','B','T'.
    """
    soup = parse_html_safe(html_text)
    results = []

    # 1) listas comuns
    try:
        candidates = soup.select(".history__list li, .history li, .result-list li, .results li, .game-history li, .live-history__item, .history-item")
        for el in candidates:
            txt = el.get_text(" ", strip=True)
            lab = _norm_label(txt)
            if lab:
                results.append(lab)
    except Exception:
        pass

    # 2) tabela
    if not results:
        try:
            for tr in soup.select("table tbody tr"):
                cols = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
                for c in cols:
                    lab = _norm_label(c)
                    if lab:
                        results.append(lab)
                        break
        except Exception:
            pass

    # 3) spans/divs curtos
    if not results:
        try:
            for el in soup.select("span, div"):
                txt = el.get_text(" ", strip=True)
                if not txt or len(txt) > 80:
                    continue
                lab = _norm_label(txt)
                if lab:
                    results.append(lab)
        except Exception:
            pass

    # 4) fallback regex
    if not results:
        for m in re.finditer(r'\b(Player|Banker|Tie|Empate|P:|B:|T:)\b', html_text, re.IGNORECASE):
            lab = _norm_label(m.group(0))
            if lab:
                results.append(lab)

    # dedup consecutivo
    filtered = [r for r in results if r in ('P','B','T')]
    dedup = []
    for r in filtered:
        if not dedup or dedup[-1] != r:
            dedup.append(r)
    return dedup

# -----------------------
# ESTRATÉGIAS (todas)
# -----------------------
def oposto(c): return 'P' if c == 'B' else 'B'
def detectar_rampa(hist): return len(hist) >= 3 and hist[-1] == hist[-2] == hist[-3]
def detectar_rampa_invertida(hist): return len(hist) >= 3 and (hist[-3] == oposto(hist[-2]) == oposto(hist[-1]))
def detectar_barreira_de_4(hist): return len(hist) >= 4 and hist[-1] == hist[-2] == hist[-3] == hist[-4]
def detectar_padrao_3x2(hist): return len(hist) >= 5 and hist[-5] == hist[-4] and hist[-3] == hist[-2] and hist[-1] == hist[-3]
def detectar_parzinho(hist): return len(hist) >= 4 and hist[-4] == hist[-3] and hist[-2] == hist[-1]
def detectar_perninhas(hist): return len(hist) >= 6 and hist[-6] == hist[-4] == hist[-2]
def detectar_torres_gemeas(hist): return len(hist) >= 4 and hist[-4] == hist[-3] and hist[-2] == hist[-1] and hist[-4] == hist[-2]
def detectar_v(hist): return len(hist) >= 3 and hist[-3] == hist[-1] and hist[-2] != hist[-1]
def detectar_repeticao_quinta(hist): return len(hist) >= 5 and hist[-1] == hist[-5]
def detectar_quebra_surf(hist): return len(hist) >= 5 and hist[-4] == hist[-3] == hist[-2] and hist[-1] != hist[-2] and hist[-1] == hist[-4]
def detectar_empate_seco(hist): return len(hist) >= 2 and hist[-1] == 'T' and hist[-2] == 'T'

# Strategy: 3 repeats -> bet OPPOSITE (sequence strategy)
def estrategia_seq3(hist):
    if len(hist) >= 3 and hist[-1] == hist[-2] == hist[-3] and hist[-1] in ('P','B'):
        return ("Seq3", oposto(hist[-1]))
    return None

# Strategy: alternation detect (pattern like P B P B etc) -> bet predicted next (opposite of last)
def estrategia_alternancia(hist):
    if len(hist) >= 4:
        last4 = hist[-4:]
        # check alternating pattern: a b a b
        if last4[0] == last4[2] and last4[1] == last4[3] and last4[0] != last4[1] and last4[0] in ('P','B'):
            # next would be last4[1] (pattern a b a b -> next a)
            # We'll bet opposite of last? choose safe: bet same as last4[0]? We'll suggest opposite of last for diversity
            return ("Alternancia", oposto(last4[-1]))
    return None

# Strategy: majority of last N (e.g., 10) -> bet that color (or opposite?) We'll bet the majority (follow momentum)
def estrategia_majority(hist, n=10):
    sample = [x for x in list(hist)[-n:] if x in ('P','B')]
    if len(sample) >= 4:
        cnt = Counter(sample)
        most, count = cnt.most_common(1)[0]
        # require a clear major (>= ceil(n/2) or at least > len(sample)/2)
        if count > len(sample) / 2:
            return (f"Major_{n}", most)
    return None

# Combine older pattern detectors into single function with priority
def gerar_sinais_completos(hist):
    """Return list of (padrao, sugestao) ordered by priority."""
    sinais = []

    # High-priority classic patterns (from old code)
    if detectar_rampa(hist):
        sinais.append(("Rampa", oposto(hist[-1])))
    if detectar_rampa_invertida(hist):
        sinais.append(("Rampa Invertida", hist[-1]))
    if detectar_barreira_de_4(hist):
        sinais.append(("Barreira de 4", oposto(hist[-1])))
    if detectar_padrao_3x2(hist):
        sinais.append(("3x2", oposto(hist[-1])))
    if detectar_parzinho(hist):
        sinais.append(("Parzinho", oposto(hist[-1])))
    if detectar_perninhas(hist):
        sinais.append(("Perninhas", hist[-1]))
    if detectar_torres_gemeas(hist):
        sinais.append(("Torres Gêmeas", oposto(hist[-1])))
    if detectar_v(hist):
        sinais.append(("V", oposto(hist[-1])))
    if detectar_repeticao_quinta(hist):
        sinais.append(("Repetição na 5ª", hist[-1]))
    if detectar_quebra_surf(hist):
        sinais.append(("Quebra de Surf", hist[-1]))
    if detectar_empate_seco(hist):
        sinais.append(("Empate Seco (T,T)", "T"))

    # Additional strategies requested
    s = estrategia_seq3(hist)
    if s:
        sinais.append(s)
    s = estrategia_alternancia(hist)
    if s:
        sinais.append(s)
    s = estrategia_majority(hist, n=10)
    if s:
        sinais.append(s)

    # Deduplicate by suggestion preserving order: keep first occurrence for each suggestion
    seen = set()
    unique = []
    for padrao, sug in sinais:
        if sug not in seen:
            unique.append((padrao, sug))
            seen.add(sug)
    return unique

# -----------------------
# Estatísticas 24h
# -----------------------
def compute_stats_24h():
    prune_events()
    total = len(events)
    wins = sum(1 for e in events if e["outcome"] == "win")
    losses = sum(1 for e in events if e["outcome"] == "loss")
    ties_ = sum(1 for e in events if e["outcome"] == "tie")
    taxa = (wins / total * 100) if total else 0.0
    return {"wins": wins, "losses": losses, "ties": ties_, "total": total, "accuracy": taxa}

def montar_painel_text():
    s = compute_stats_24h()
    panel = (
        f"📊 PAINEL (últimas 24h)\n"
        f"✅ Vitórias: {s['wins']}\n"
        f"❌ Derrotas: {s['losses']}\n"
        f"🤝 Empates: {s['ties']}\n"
        f"🎯 Liquidações: {s['total']}\n"
        f"📈 Assertividade: {s['accuracy']:.2f}%\n"
    )
    return panel

# -----------------------
# Mensagens fixas (exatas)
# -----------------------
def msg_signal_for(sugestao):
    if sugestao == 'P':
        return "💡JOGADA DECTETADA💡\n👉🏿APOSTAR NA COR 🔵\nSEM ESQUECER O EMPATE🟡"
    if sugestao == 'B':
        return "💡JOGADA DECTETADA💡\n👉🏿APOSTAR NA COR 🔴\nSEM ESQUECER O EMPATE🟡"
    return "💡JOGADA DECTETADA💡\n👉🏿APOSTAR NA COR 🟡\nSEM ESQUECER O EMPATE🟡"

ANALYSE_TEXT = "💡ANALISANDO PROXIMA JOGADA🤌🏾"
def msg_gale(n, sugestao):
    emoji = "🔵" if sugestao == 'P' else ("🔴" if sugestao == 'B' else "🟡")
    return f"⚠️ GALE {n} — REENTRADA EM {emoji}"

MSG_WIN = "🤑ACERTAMOS🤑"
MSG_LOSS = "💔DERROTA😪"
MSG_TIE = "⚪ EMPATE ⚪"

# -----------------------
# Anunciar e liquidar (fluxo)
# -----------------------
def announce_opportunity(padrao, sugestao):
    # send analysing then the signal message (both will be scheduled for deletion)
    analysis_mid = telegram_send(ANALYSE_TEXT)
    signal_mid = telegram_send(msg_signal_for(sugestao))
    # schedule deletion for analysis + signal after DELETE_AFTER
    schedule_delete([analysis_mid, signal_mid], delay=DELETE_AFTER)
    return signal_mid, analysis_mid

def post_result_and_stats_and_schedule_deletes(analysis_mid, outcome, plan_snapshot):
    # outcome: 'win'|'loss'|'tie'
    if outcome == "win":
        txt = f"{MSG_WIN}\nPadrão: {plan_snapshot.get('padrao')}\nTentativa (gale): {plan_snapshot.get('gale')}"
    elif outcome == "tie":
        txt = f"{MSG_TIE}\nPadrão: {plan_snapshot.get('padrao')}\nTentativa (gale): {plan_snapshot.get('gale')}"
    else:
        txt = f"{MSG_LOSS}\nPadrão: {plan_snapshot.get('padrao')}\nTentativa (gale): {plan_snapshot.get('gale')}"

    result_mid = telegram_send(txt)
    stats_mid = telegram_send(montar_painel_text())
    # delete analysis message and the stats message after DELETE_AFTER
    schedule_delete([analysis_mid, stats_mid], delay=DELETE_AFTER)
    return result_mid, stats_mid

def settle_plan_with(new_head):
    """
    Called when a new result (new_head) is detected.
    """
    global ACTIVE_PLAN
    if not ACTIVE_PLAN:
        return

    call = ACTIVE_PLAN.get("sugestao")
    gale = ACTIVE_PLAN.get("gale", 0)
    padrao = ACTIVE_PLAN.get("padrao")
    analysis_mid = ACTIVE_PLAN.get("analysis_mid")

    # WIN
    if new_head == call:
        append_event("win", padrao, call, gale)
        log(f"ACERTO: plan {call} padrao {padrao} gale {gale}")
        snap = {"sugestao": call, "padrao": padrao, "gale": gale}
        ACTIVE_PLAN = None
        post_result_and_stats_and_schedule_deletes(analysis_mid, "win", snap)
        return

    # TIE
    if new_head == 'T':
        append_event("tie", padrao, call, gale)
        log(f"EMPATE: plan {call} padrao {padrao} gale {gale}")
        snap = {"sugestao": call, "padrao": padrao, "gale": gale}
        # keep ACTIVE_PLAN unchanged (empates não consomem gale)
        post_result_and_stats_and_schedule_deletes(analysis_mid, "tie", snap)
        return

    # LOSS (other color)
    if new_head in ('P','B') and new_head != call:
        if gale < 2:
            ACTIVE_PLAN["gale"] = gale + 1
            log(f"LOSS parcial -> entrando GALE {gale+1} para plan {call}")
            mid = telegram_send(msg_gale(gale+1, call))
            schedule_delete([mid], delay=DELETE_AFTER)
            return
        else:
            append_event("loss", padrao, call, gale)
            log(f"DERROTA final: plan {call} padrao {padrao} gale {gale}")
            snap = {"sugestao": call, "padrao": padrao, "gale": gale}
            ACTIVE_PLAN = None
            post_result_and_stats_and_schedule_deletes(analysis_mid, "loss", snap)
            return

# -----------------------
# MAIN LOOP (coordenação)
# -----------------------
def main_loop():
    global HISTORY, ACTIVE_PLAN, last_head
    load_events()
    log("🤖 MESSIAS BAC BO iniciado — monitorando CasinoScores.")
    test_mid = telegram_send("🤖🎰 MESSIAS BAC BO INICIADO 💵🧠\n🪬ANÁLISE EM CURSO")
    if test_mid is None:
        log("Aviso: falha ao enviar mensagem de teste para Telegram (verifica token/chat).")

    while True:
        try:
            headers = {"User-Agent": "Mozilla/5.0"}
            r = requests.get(SOURCE_URL, headers=headers, timeout=12)
            parsed = extract_results_from_html(r.text)  # deduped older->newer

            if not parsed:
                log("Nenhum resultado extraído; tentando novamente.")
                time.sleep(CHECK_INTERVAL)
                continue

            # append only new tail items to HISTORY
            for item in parsed:
                if not HISTORY or item != HISTORY[-1]:
                    HISTORY.append(item)

            head = HISTORY[-1] if HISTORY else None

            # When new head appears
            if head and head != last_head:
                log(f"Novo head detectado: {head} | HISTORY tail: {list(HISTORY)[-10:]}")
                # If there's active plan -> settle using new head
                if ACTIVE_PLAN:
                    settle_plan_with(head)
                else:
                    # if no plan -> detect pattern and announce
                    signals = gerar_sinais_completos(list(HISTORY))
                    if signals:
                        padrao, sugestao = signals[0]
                        # announce (send analysis & signal); returns mids
                        signal_mid, analysis_mid = announce_opportunity(padrao, sugestao)
                        ACTIVE_PLAN = {"sugestao": sugestao, "padrao": padrao, "gale": 0, "analysis_mid": analysis_mid}
                        log(f"OPORTUNIDADE anunciada: {padrao} -> {sugestao} (analysis_mid={analysis_mid})")
                last_head = head

            time.sleep(CHECK_INTERVAL)
        except KeyboardInterrupt:
            log("Parando por KeyboardInterrupt")
            break
        except Exception as e:
            log("Erro no main loop: " + str(e))
            traceback.print_exc()
            time.sleep(6)

# -----------------------
# START
# -----------------------
if __name__ == "__main__":
    main_loop()
