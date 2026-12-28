import os
import re
import json
import base64
import requests
import telebot
from datetime import datetime
from PIL import Image, ImageOps
from http.server import HTTPServer, BaseHTTPRequestHandler
import threading

BOT_TOKEN = os.environ.get("BOT_TOKEN")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
OCR_API_KEY = os.environ.get("OCR_API_KEY", "helloworld")
ALLOWED_USER_ID = 198617915
REPO_NAME = "gaifullintimur/sport-dashboard"
FILE_PATH = "workouts.json"

bot = telebot.TeleBot(BOT_TOKEN)
ocr = RapidOCR()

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

def ocr_with_boxes(img_path):
    img = Image.open(img_path).convert("RGB")
    gray_pixels = list(img.convert("L").resize((100, 100)).getdata())
    if sum(gray_pixels) / len(gray_pixels) < 128:
        img = ImageOps.invert(img)

    w, h = img.size
    # Ограничиваем максимальную ширину до 900px, чтобы не превысить 512 МБ RAM на Render
    if w > 900:
        new_h = int(h * (900 / w))
        img = img.resize((900, new_h), Image.Resampling.LANCZOS)
        w, h = img.size

    items = []
    step, chunk_h = 1000, 1200
    for top in range(0, h, step):
        bottom = min(h, top + chunk_h)
        crop = img.crop((0, top, w, bottom))
        temp_path = f"_crop_{top}.png"
        crop.save(temp_path)
        res, _ = ocr(temp_path)
        if os.path.exists(temp_path):
            os.remove(temp_path)
        if res:
            for r in res:
                box, txt = r[0], r[1].strip()
                if not txt:
                    continue
                y_c = top + (box[0][1] + box[2][1]) / 2.0
                x_c = (box[0][0] + box[2][0]) / 2.0
                box_h = abs(box[2][1] - box[0][1])
                if not any(abs(it[0] - y_c) < 15 and it[3] == txt for it in items):
                    items.append((y_c, x_c, box_h, txt))

    items.sort(key=lambda x: (round(x[0] / 12), x[1]))
    return items

def parse_huawei_card(items):
    lines = [it[3] for it in items]
    full_text = " \n ".join(lines)
    text_lower = full_text.lower()
    date_str, time_str = get_date_time(full_text)

    dur_min, dur_y = 0.0, 0.0
    for y_c, x_c, box_h, txt in items:
        m_hms = re.search(r'\b(\d{1,2}):(\d{2}):(\d{2})\b', txt)
        if m_hms:
            h, m, s = map(int, m_hms.groups())
            dur_min = round(h * 60 + m + s / 60.0, 1)
            dur_y = y_c
            break

    dist_km, is_meters, is_indoor_kcal_top = 0.0, False, False
    above_dur = [it for it in items if (dur_y == 0 or it[0] < dur_y - 25)]
    above_dur.sort(key=lambda x: -x[2])

    top_text = " ".join([it[3].lower() for it in above_dur])
    has_kcal_on_top = "ккал" in top_text or "kcal" in top_text

    if not has_kcal_on_top:
        for y_c, x_c, box_h, txt in above_dur:
            clean = txt.replace(" ", "")
            m_dec = re.search(r'(\d{1,3}[.,]\d{2})', clean)
            if m_dec and ":" not in txt and "'" not in txt:
                val = float(m_dec.group(1).replace(",", "."))
                if 0.1 <= val <= 300.0:
                    dist_km = val
                    break

        if dist_km == 0.0 and above_dur:
            max_h, top_y = above_dur[0][2], above_dur[0][0]
            same_line = [it for it in above_dur if abs(it[0] - top_y) < 30 and it[2] >= max_h * 0.6]
            same_line.sort(key=lambda x: x[1])
            merged = "".join([it[3] for it in same_line]).replace(" ", "")
            m_int = re.search(r'(\d{3,5})', merged)
            if m_int:
                raw_num = int(m_int.group(1))
                is_swim_text = any(w in text_lower for w in ["бассейн", "swolf", "вольный", "брасс", "кроль"])
                if raw_num >= 600 or is_swim_text:
                    dist_km = round(raw_num / 1000.0, 2)
                    is_meters = True
                else:
                    is_indoor_kcal_top = True
    else:
        is_indoor_kcal_top = True

    kcal = None
    if dur_y > 0:
        cals = []
        for y_c, x_c, box_h, txt in items:
            if dur_y - 15 <= y_c <= dur_y + 420 and box_h >= 24:
                m_cal = re.match(r'^(\d{2,4})(?:\s*ккал)?$', txt.strip().lower())
                if m_cal and int(m_cal.group(1)) >= 20:
                    cals.append((y_c, x_c, int(m_cal.group(1))))
        if cals:
            cals.sort(key=lambda c: c[1])
            kcal = cals[0][2]

    start_blocks_y = dur_y + 450 if dur_y > 0 else 500
    big_nums = []
    for y_c, x_c, box_h, txt in items:
        if y_c > start_blocks_y and box_h >= 26 and not any(c in txt for c in "'/:%"):
            m_num = re.match(r'^(\d{1,3})$', txt.strip())
            if m_num:
                big_nums.append((y_c, x_c, int(m_num.group(1))))

    pairs, used = [], set()
    for i in range(len(big_nums)):
        if i in used:
            continue
        y1, x1, v1 = big_nums[i]
        row = [(x1, v1, i)]
        for j in range(i + 1, len(big_nums)):
            if j not in used and abs(y1 - big_nums[j][0]) <= 25:
                row.append((big_nums[j][1], big_nums[j][2], j))
        if len(row) >= 2:
            row.sort(key=lambda r: r[0])
            for _, _, idx_used in row:
                used.add(idx_used)
            pairs.append((y1, row[0][1], row[1][1]))

    avg_hr, max_hr, hr_pair_y = None, None, 0
    for y_p, left_v, right_v in pairs:
        if 55 <= left_v <= 215 and 65 <= right_v <= 220 and right_v >= left_v:
            avg_hr, max_hr, hr_pair_y = left_v, right_v, y_p
            break

    avg_cad = None
    for y_p, left_v, right_v in pairs:
        if y_p > hr_pair_y + 550 and right_v >= left_v:
            if (is_meters and 12 <= left_v <= 60) or (not is_meters and 120 <= left_v <= 220):
                avg_cad = left_v
                break

    if any(w in text_lower for w in ["ноуборд", "snowboard", "на лыжах", "пробежки", "спуск"]) or (avg_hr is None and kcal is None and dist_km > 0):
        sport = "Snowboarding"
    elif any(w in text_lower for w in ["велотренажер", "велотренажёр", "indoor cycling"]) or is_indoor_kcal_top:
        sport = "Indoor_cycling"
        dist_km = 0.0
    elif any(w in text_lower for w in ["бассейн", "swolf", "вольный", "брасс", "кроль"]) or is_meters:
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
    bot.reply_to(
        message,
        "👋 Привет! Я работаю в облаке 24/7. Отправь мне экспортную картинку тренировки из Huawei Health (как «Файл» без сжатия), и я добавлю её на сайт.\n\n"
        "📦 Команда /backup — скачать актуальный файл workouts.json."
    )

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
        items = ocr_with_boxes(temp_img)
        workout = parse_huawei_card(items)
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
            bot.reply_to(message, f"❌ Ошибка записи на GitHub: {put_resp.status_code} ({put_resp.text[:150]})")
    finally:
        if os.path.exists(temp_img):
            os.remove(temp_img)

from http.server import HTTPServer, BaseHTTPRequestHandler
import threading

class PingHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is running")

    do_HEAD = do_GET

def run_web():
    port = int(os.environ.get("PORT", 10000))
    HTTPServer(("0.0.0.0", port), PingHandler).serve_forever()

threading.Thread(target=run_web, daemon=True).start()
print("Облачный бот запущен...")
bot.infinity_polling()
