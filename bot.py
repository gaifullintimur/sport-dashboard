import os
import re
import json
import base64
import requests
import telebot
from datetime import datetime
from PIL import Image
from http.server import HTTPServer, BaseHTTPRequestHandler
import threading

BOT_TOKEN = os.environ.get("BOT_TOKEN")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
OCR_API_KEY = os.environ.get("OCR_API_KEY", "helloworld")
ALLOWED_USER_ID = 198617915
REPO_NAME = "gaifullintimur/sport-dashboard"
FILE_PATH = "workouts.json"

bot = telebot.TeleBot(BOT_TOKEN)
db_lock = threading.Lock()

def get_date_time(full_text):
    m_card = re.search(r'\b(\d{2})\.(\d{2})\.(202\d)[,\s]+([01]?\d|2[0-3]):([0-5]\d)\b', full_text)
    if m_card:
        d, m, y, hh, mm = m_card.groups()
        return f"{y}-{m}-{d}", f"{int(hh):02d}:{mm}"
    m_date = re.search(r'\b(\d{2})\.(\d{2})\.(202\d)\b', full_text)
    if m_date:
        d, m, y = m_date.groups()
        times = re.findall(r'(?<!:)\b([01]?\d|2[0-3]):([0-5]\d)\b(?!:)', full_text)
        t_str = f"{int(times[0][0]):02d}:{times[0][1]}" if times else "12:00"
        return f"{y}-{m}-{d}", t_str
    dt = datetime.now()
    return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M")

def cloud_ocr(img_path):
    img = Image.open(img_path).convert("RGB")
    w, h = img.size
    if w > 900:
        img = img.resize((900, int(h * (900 / w))), Image.Resampling.LANCZOS)
        w, h = img.size

    ocr_url = "https://api." + "ocr." + "space/parse/image"
    full_lines = []
    step, chunk_h = 2200, 2500
    for top in range(0, h, step):
        bottom = min(h, top + chunk_h)
        crop = img.crop((0, top, w, bottom))
        temp_jpg = f"_ocr_{top}.jpg"
        crop.save(temp_jpg, format="JPEG", quality=85)

        with open(temp_jpg, "rb") as f:
            resp = requests.post(
                ocr_url,
                files={"file": f},
                data={"apikey": OCR_API_KEY, "language": "rus", "isOverlayRequired": "false", "OCREngine": "2"}
            )
        if os.path.exists(temp_jpg):
            os.remove(temp_jpg)

        if resp.status_code == 200:
            data = resp.json()
            for parsed in data.get("ParsedResults", []):
                text = parsed.get("ParsedText", "")
                for line in text.splitlines():
                    clean = line.strip()
                    if clean and clean not in full_lines:
                        full_lines.append(clean)
    return full_lines

def parse_huawei_text(lines):
    full_text = "\n".join(lines)
    text_lower = full_text.lower()
    date_str, time_str = get_date_time(full_text)

    # 1. Длительность (ЧЧ:ММ:СС)
    dur_min = 0.0
    m_hms = re.search(r'\b(\d{1,2}):(\d{2}):(\d{2})\b', full_text)
    if m_hms:
        h, m, s = map(int, m_hms.groups())
        dur_min = round(h * 60 + m + s / 60.0, 1)

    # 2. Дистанция
    dist_km = 0.0
    is_meters = False
    is_swim = any(w in text_lower for w in ["бассейн", "swolf", "вольный", "брасс", "кроль", "гребк"])

    if is_swim:
        top_clean = re.sub(r'\d+\s*(?:ккал|kcal)', '', "\n".join(lines[:8]), flags=re.IGNORECASE)
        m_list = re.findall(r'\b(\d(?:[\s\n]?\d){2,3})\b', top_clean)
        for m_val in m_list:
            meters = int(re.sub(r'\s+', '', m_val))
            if 500 <= meters <= 10000 and meters not in (2024, 2025, 2026, 2027):
                dist_km = round(meters / 1000.0, 2)
                is_meters = True
                break

    if dist_km == 0.0:
        # 1. Ищем число формата X,XX или XX,XX с единицей км/km (даже если склеилось в "6,01км", но не "км/ч")
        m_km = re.search(r'(\d{1,3}[.,]\d{2})\s*(?:км|km)(?!\s*/)', text_lower)
        if m_km:
            val = float(m_km.group(1).replace(",", "."))
            if 0.1 <= val <= 300.0:
                dist_km = val

        # 2. Если единица измерения потерялась — берём первое число формата X,XX в верхних 20 строках
        if dist_km == 0.0:
            for line in lines[:20]:
                if "/" not in line and ":" not in line and "'" not in line:
                    m_num = re.search(r'(?<!\d)(\d{1,3}[.,]\d{2})(?!\d)', line)
                    if m_num:
                        val = float(m_num.group(1).replace(",", "."))
                        if 0.1 <= val <= 300.0:
                            dist_km = val
                            break

    # 3. Активные калории
    kcal = None
    cals = [int(x) for x in re.findall(r'\b(\d{2,4})\s*(?:ккал|kcal)', text_lower)]
    if len(cals) >= 2:
        kcal = min(cals[:2])
    elif len(cals) == 1:
        kcal = cals[0]
    else:
        for line in lines[:15]:
            if ":" not in line and "." not in line and "," not in line and "/" not in line:
                m_c = re.search(r'\b(\d{3,4})\b', line)
                if m_c:
                    val = int(m_c.group(1))
                    if 120 <= val <= 3500 and val not in (2024, 2025, 2026, 2027) and val != int(dist_km * 1000):
                        kcal = val
                        break

    # 4. Средний и максимальный пульс (приоритет крупным цифрам из блока Пульс)
    avg_hr = None
    max_hr = None

    for i, line in enumerate(lines):
        if "пульс" in line.lower() and "восстановлен" not in line.lower() and "средний" not in line.lower():
            hr_lines = []
            for next_line in lines[i+1:i+20]:
                nl = next_line.lower()
                if any(stop in nl for stop in ["темп", "каденс", "частота", "восстановлен"]):
                    break
                hr_lines.append(next_line)
            block = " ".join(hr_lines)
            nums = [int(x) for x in re.findall(r'\b(\d{2,3})\b', block) if 55 <= int(x) <= 215 and int(x) != 100]
            if len(nums) >= 2:
                avg_hr = nums[0]
                bigger = [n for n in nums[1:] if n >= avg_hr]
                max_hr = bigger[0] if bigger else nums[1]
                break

    # Запасной вариант из мелкой шапки, если блок Пульс не найден
    if avg_hr is None:
        m_avg = re.search(r'\b(\d{2,3})\s*(?:уд\.?/мин|bpm)', text_lower)
        if m_avg and 55 <= int(m_avg.group(1)) <= 215:
            avg_hr = int(m_avg.group(1))
    if avg_hr and max_hr is None:
        max_hr = avg_hr

    # 5. Каденс / темп гребков
    avg_cad = None
    m_cad = re.search(r'\b(\d{1,3})\s*(?:шаг\.?/мин|об\.?/мин|раз/мин|spm|rpm)', text_lower)
    if m_cad and int(m_cad.group(1)) >= 12:
        avg_cad = int(m_cad.group(1))
    else:
        for i, line in enumerate(lines):
            if any(w in line.lower() for w in ["частота шагов", "темп гребков"]):
                block = " ".join(lines[i:i+6])
                nums = [int(x) for x in re.findall(r'\b(\d{1,3})\b', block) if 12 <= int(x) <= 220]
                if nums:
                    avg_cad = nums[0]
                    break

    # 6. Вид спорта
    if any(w in text_lower for w in ["в помещении", "беговая дорожка", "treadmill", "indoor run"]):
        sport = "Indoor_running"
    elif any(w in text_lower for w in ["бег", "частота шагов", "шаг/мин", "длина шага", "время контакта"]):
        sport = "Outdoor_running"
    elif any(w in text_lower for w in ["ноуборд", "snowboard", "на лыжах", "пробежки", "спуск"]) or (avg_hr is None and kcal is None and dist_km > 0):
        sport = "Snowboarding"
    elif any(w in text_lower for w in ["велотренажер", "велотренажёр", "indoor cycling"]):
        sport = "Indoor_cycling"
        dist_km = 0.0
    elif is_swim or is_meters:
        sport = "Pool_swimming"
    elif "открытой воде" in text_lower:
        sport = "Open_water"
    elif any(w in text_lower for w in ["велосипед", "cycling"]) or (dist_km > 0 and dur_min > 0 and (dist_km / (dur_min / 60.0)) > 17.5 and not avg_cad):
        sport = "Outdoor_cycling"
    elif any(w in text_lower for w in ["беговая дорожка", "treadmill"]):
        sport = "Indoor_running"
    elif dist_km > 0 or avg_cad:
        sport = "Outdoor_running"
    else:
        sport = "Strength_training"

    avg_speed = round(dist_km / (dur_min / 60.0), 1) if dur_min > 0 and dist_km > 0 else None
    return {
        "Date": date_str, "Time": time_str, "Sport": sport,
        "Duration_min": dur_min, "Distance_km": dist_km, "Avg_Speed_kmh": avg_speed,
        "Avg_HR": avg_hr, "Max_HR": max_hr, "Avg_Cadence": avg_cad, "Calories_kcal": kcal
    }

def get_github_db():
    api_url = "https:" + "//api." + "github." + f"com/repos/{REPO_NAME}/contents/{FILE_PATH}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github.v3+json"}
    resp = requests.get(api_url, headers=headers)
    if resp.status_code == 200:
        data = resp.json()
        content = json.loads(base64.b64decode(data["content"]).decode("utf-8"))
        return content, data["sha"], api_url, headers
    return [], None, api_url, headers

@bot.message_handler(commands=["start", "help"])
def send_welcome(message):
    if message.from_user.id != ALLOWED_USER_ID:
        return
    bot.reply_to(message, "👋 Привет! Облачный бот готов. Отправь мне картинку тренировки из Huawei Health (как «Файл»), и я добавлю её на сайт.\n\n📦 Команда /backup — скачать базу workouts.json.")

@bot.message_handler(commands=["backup"])
def send_backup(message):
    if message.from_user.id != ALLOWED_USER_ID:
        return
    content, _, _, _ = get_github_db()
    backup_name = f"workouts_backup_{datetime.now().strftime('%Y-%m-%d')}.json"
    with open(backup_name, "w", encoding="utf-8") as f:
        json.dump(content, f, ensure_ascii=False, indent=2)
    with open(backup_name, "rb") as f:
        bot.send_document(message.chat.id, f, caption=f"📦 Полный бэкап базы ({len(content)} тренировок)")
    os.remove(backup_name)

@bot.message_handler(content_types=["document", "photo"])
def handle_image(message):
    if message.from_user.id != ALLOWED_USER_ID:
        return

    bot.reply_to(message, "⏳ Распознаю карточку тренировки...")
    file_id = message.document.file_id if message.content_type == "document" else message.photo[-1].file_id
    file_info = bot.get_file(file_id)
    downloaded = bot.download_file(file_info.file_path)

    temp_img = f"tg_{file_id}.jpg"
    with open(temp_img, "wb") as f:
        f.write(downloaded)

    try:
        lines = cloud_ocr(temp_img)
        if not lines:
            bot.reply_to(message, "❌ Не удалось прочитать текст с картинки. Попробуйте отправить как «Файл».")
            return

        workout = parse_huawei_text(lines)
        content, sha, api_url, headers = get_github_db()

        is_dup = any(w["Date"] == workout["Date"] and w["Time"] == workout["Time"] and w["Sport"] == workout["Sport"] for w in content)
        if is_dup:
            bot.reply_to(message, "⚠️ Эта тренировка уже есть в базе на сайте.")
            return

        content.append(workout)
        content.sort(key=lambda x: (x["Date"], x["Time"]))
        encoded = base64.b64encode(json.dumps(content, ensure_ascii=False, indent=2).encode("utf-8")).decode("utf-8")

        payload = {"message": f"Add {workout['Date']} {workout['Sport']}", "content": encoded}
        if sha:
            payload["sha"] = sha

        put_resp = requests.put(api_url, headers=headers, json=payload)
        if put_resp.status_code in (200, 201):
            bot.reply_to(
                message,
                f"✅ Добавлено на сайт (всего в базе: {len(content)}):\n"
                f"📅 {workout['Date']} {workout['Time']} | 🏅 {workout['Sport']}\n"
                f"📏 {workout['Distance_km']} км | ⏱ {workout['Duration_min']} мин\n"
                f"❤️ Пульс: {workout['Avg_HR']}/{workout['Max_HR']} | 🔥 {workout['Calories_kcal']} ккал"
            )
        else:
            bot.reply_to(message, f"❌ Ошибка записи на GitHub: {put_resp.status_code}")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: {e}")
    finally:
        if os.path.exists(temp_img):
            os.remove(temp_img)

class PingHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", "2")
        self.end_headers()

def run_web():
    port = int(os.environ.get("PORT", 10000))
    HTTPServer(("0.0.0.0", port), PingHandler).serve_forever()

import time

threading.Thread(target=run_web, daemon=True).start()
print("Облачный бот запущен...")

while True:
    try:
        bot.infinity_polling(timeout=20, long_polling_timeout=20)
    except Exception as e:
        print(f"Сбой связи с Telegram: {e}. Перезапуск через 5 сек...")
        time.sleep(5)
