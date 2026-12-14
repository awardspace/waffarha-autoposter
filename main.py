import os
import io
import re
import csv
import json
import time
import random
import requests
from PIL import Image, ImageFilter


def get_env_clean(key):
    val = os.getenv(key)
    return val.strip() if val else ""


SHEET_CSV_URL = get_env_clean("SHEET_CSV_URL")
GEMINI_API_KEY = get_env_clean("GEMINI_API_KEY")
IMGBB_API_KEY = get_env_clean("IMGBB_API_KEY")

FB_PAGE_ID = get_env_clean("FB_PAGE_ID")
FB_ACCESS_TOKEN = get_env_clean("FB_ACCESS_TOKEN")

LOG_FILE = "posted_log.json"
IMAGES_DIR = "images"
MIN_HOURS_BETWEEN_POSTS = 2


def normalize_sheet_url(url):
    match = re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", url)
    if match and "output=csv" not in url and "format=csv" not in url and "tqx=out:csv" not in url:
        sheet_id = match.group(1)
        return f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv"
    return url


def load_log():
    if os.path.exists(LOG_FILE):
        with open(LOG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data.get("posted_images"), list):
            data["posted_images"] = []
        if not isinstance(data.get("last_brand"), str):
            data["last_brand"] = ""
        return data
    return {"posted_images": [], "last_brand": "", "last_post_ts": 0}


def save_log(log_data):
    with open(LOG_FILE, "w", encoding="utf-8") as f:
        json.dump(log_data, f, ensure_ascii=False, indent=2)


def prepare_clean_images(image_path):
    base = Image.open(image_path).convert("RGB")
    clean_post_img = Image.frombytes("RGB", base.size, base.tobytes())
    clean_post_path = "ready_to_post.jpg"
    clean_post_img.save(clean_post_path, format="JPEG", quality=95, optimize=True)

    story_w, story_h = 1080, 1920
    bg_img = clean_post_img.resize((story_w, story_h), Image.Resampling.LANCZOS)
    bg_img = bg_img.filter(ImageFilter.GaussianBlur(radius=40))

    dark_overlay = Image.new("RGBA", (story_w, story_h), (0, 0, 0, 55))
    story_canvas = Image.alpha_composite(bg_img.convert("RGBA"), dark_overlay)

    fg_img = clean_post_img.copy()
    max_fg_w = int(story_w * 0.92)
    max_fg_h = int(story_h * 0.72)
    fg_img.thumbnail((max_fg_w, max_fg_h), Image.Resampling.LANCZOS)

    paste_x = (story_w - fg_img.width) // 2
    paste_y = (story_h - fg_img.height) // 2
    story_canvas.paste(fg_img, (paste_x, paste_y))

    story_rgb = story_canvas.convert("RGB")
    clean_story_img = Image.frombytes("RGB", story_rgb.size, story_rgb.tobytes())
    clean_story_path = "ready_story.jpg"
    clean_story_img.save(clean_story_path, format="JPEG", quality=95, optimize=True)

    return clean_post_path, clean_story_path


def find_brand_images(code_field):
    if not os.path.exists(IMAGES_DIR):
        return []
    codes = [c.strip().upper() for c in code_field.split(",") if c.strip()]
    valid_ext = (".PNG", ".JPG", ".JPEG", ".WEBP")
    matched = []
    for root, _, files in os.walk(IMAGES_DIR):
        for fname in sorted(files):
            upper_name = fname.strip().upper()
            if not upper_name.endswith(valid_ext):
                continue
            for code_clean in codes:
                if (
                    upper_name.startswith(code_clean + "_")
                    or upper_name.startswith(code_clean + ".")
                    or upper_name.startswith(code_clean + "-")
                ):
                    rel_path = os.path.join(root, fname).replace("\\", "/")
                    matched.append(rel_path)
                    break
    return sorted(matched)


def collect_all_eligible_designs():
    csv_url = normalize_sheet_url(SHEET_CSV_URL)
    res = requests.get(csv_url, timeout=30)
    res.encoding = "utf-8"
    lines = [line for line in res.text.splitlines() if line.strip()]
    reader = csv.DictReader(io.StringIO("\n".join(lines)))

    all_items = []
    for raw_row in reader:
        row = {(k.strip().lower() if k else ""): (v.strip() if v else "") for k, v in raw_row.items()}
        brand = row.get("brand_name", "")
        code = row.get("code", "")
        active = row.get("active", "").upper()

        if not brand or not code or active != "ON":
            continue

        imgs = find_brand_images(code)
        if not imgs:
            print("Skipping (no design uploaded yet for code):", code)
            continue

        clean_row = {
            "brand_name": brand,
            "code": code,
            "active": active,
            "details": row.get("details", ""),
            "countries": row.get("countries", ""),
        }
        for img_path in imgs:
            all_items.append((clean_row, img_path))

    return all_items


def pick_next_design(all_items, posted_images, last_brand):
    posted_set = {p.replace("\\", "/") for p in posted_images}
    unposted = [(row, img) for row, img in all_items if img not in posted_set]

    if not unposted:
        return None, None

    # تفضيل متجر مختلف عن آخر منشور إذا توفرت تصاميم غير منشورة لمتاجر أخرى
    different_brand = [(row, img) for row, img in unposted if row["brand_name"] != last_brand]
    candidates = different_brand if different_brand else unposted

    return candidates[0]


def upload_to_imgbb(image_path):
    with open(image_path, "rb") as f:
        res = requests.post(
            "https://api.imgbb.com/1/upload",
            data={"key": IMGBB_API_KEY},
            files={"image": f},
            timeout=30
        )
    res.raise_for_status()
    return res.json()["data"]["url"]


def detect_market(countries_str):
    has_eg = "مصر" in countries_str
    has_gulf = any(k in countries_str for k in ["السعودية", "الإمارات", "الامارات", "الخليج", "الشرق الأوسط"])
    if has_eg and not has_gulf:
        return "EG"
    if has_gulf and not has_eg:
        return "GULF"
    return "BOTH"


def generate_marketing_copy(row):
    market = detect_market(row.get("countries", ""))
    if market == "EG":
        dialect_rule = "اكتب المنشور باللهجة المصرية الجذابة واستخدم الجنيه المصري فقط عند ذكر أي عملة."
    elif market == "GULF":
        dialect_rule = "اكتب المنشور باللهجة السعودية والإماراتية واستخدم الريال السعودي والدرهم الإماراتي فقط عند ذكر أي عملة."
    else:
        dialect_rule = "اكتب المنشور بأسلوب عربي تسويقي جذاب يناسب المتسوقين في مصر والسعودية والإمارات."

    angles = [
        "التركيز على التوفير الذكي قبل إتمام الدفع",
        "تنبيه سريع للمتسوقين بتفعيل الكود في السلة",
        "أسلوب ودود ينصح المتابعين بعدم دفع السعر الكامل",
        "التركيز على المقاضي والهدايا والتسوق الذكي"
    ]
    angle = random.choice(angles)

    lines = [
        "اكتب منشوراً تسويقياً قصيراً وجذاباً لكوبون خصم:",
        "- المتجر: " + row["brand_name"],
        "- الكود: " + row["code"],
        "- التفاصيل: " + row["details"],
        "- الزاوية التسويقية: " + angle,
        "الشروط:",
        "1. " + dialect_rule,
        "2. لا تضع أي روابط نهائياً.",
        "3. اطلب نسخ الكود ولصقه في خانة الكوبون قبل الدفع.",
        "4. ممنوع نهائياً استخدام علامة النجمة (*) أو أي تنسيق ماركداون حول الكود أو الأقواس أو أي كلمة في النص.",
        "5. اختم المنشور بـ 7 هاشتاقات فقط لا غير: الأول ثابت وهو #وفرها ، والـ 6 هاشتاقات الباقية تكون رائجة ومتنوعة بين اسم المتجر بالعربي والإنجليزي والبلد ونوع منتجات المتجر."
    ]
    prompt = "\n".join(lines)

    models = ["gemini-2.0-flash", "gemini-flash-latest", "gemini-1.5-flash"]
    base = "https://generativelanguage.googleapis.com/v1beta/models/"
    for m in models:
        url = base + m + ":generateContent?key=" + GEMINI_API_KEY
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        try:
            res = requests.post(url, json=payload, timeout=30)
            if res.status_code == 200:
                print("Copy generated with:", m)
                data = res.json()
                raw_text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                return raw_text.replace("**", "").replace("*", "")
        except Exception as e:
            print("Model error:", m, str(e))

    fallback = [
        "🔥 وفّر على طلبك الآن من " + row["brand_name"] + "!",
        "",
        "• العرض: " + row["details"],
        "• كود الخصم: " + row["code"],
        "• انسخ الكود والصقه في خانة الكوبون قبل إتمام الدفع.",
        "",
        "#وفرها #كود_خصم #تخفيضات #عروض #تسوق_اونلاين #خصومات #كوبونات"
    ]
    return "\n".join(fallback)


def build_first_comment(brand_name, code):
    templates = [
        f"لا تدفع السعر كامل! 🛍️ انسخ كود خصم {brand_name} ({code}) والصقه في خانة الكوبون قبل إتمام الدفع.. ضبط معك الكود؟",
        f"وفّر على طلبك الآن من {brand_name} ✨ كود الخصم الفعّال: {code} — جربه في السلة قبل الدفع وشوف الفرق!",
        f"تذكير سريع قبل ما تطلب من {brand_name} 💡 لا تنسَ تستخدم الكود ({code}) في خانة الكوبون.. كم طلع لك الخصم؟",
        f"للي يجهزون سلتهم من {brand_name} الآن 🛒 هذا كود الخصم جاهز للنسخ: {code} — فعّله قبل الدفع ولا تفوّت التوفير!",
        f"كود خصم {brand_name} شغّال ومجرّب ✅ انسخ ({code}) وحطه في خانة الكوبون قبل الدفع.. شاركنا تجربتك!"
    ]
    return random.choice(templates)


def publish_fb_story(story_url):
    try:
        fb_upload_url = f"https://graph.facebook.com/v21.0/{FB_PAGE_ID}/photos"
        up_res = requests.post(
            fb_upload_url,
            data={"url": story_url, "published": "false", "access_token": FB_ACCESS_TOKEN},
            timeout=30
        ).json()
        if "id" in up_res:
            fb_story_url = f"https://graph.facebook.com/v21.0/{FB_PAGE_ID}/photo_stories"
            st_res = requests.post(
                fb_story_url,
                data={"photo_id": up_res["id"], "access_token": FB_ACCESS_TOKEN},
                timeout=30
            )
            print("Facebook Story:", st_res.status_code, st_res.text)
        else:
            print("Facebook Story Upload Error:", up_res)
    except Exception as e:
        print("Facebook Story Error:", str(e))


def publish_facebook_flow(post_url, story_url, caption, row):
    market = detect_market(row.get("countries", ""))
    if market == "EG":
        target_countries = ["EG"]
    elif market == "GULF":
        target_countries = ["SA", "AE"]
    else:
        target_countries = ["EG", "SA", "AE"]

    fb_msg = "🏷️ كود الخصم: " + row["code"] + "\n\n" + caption
    targeting = json.dumps({"geo_locations": {"countries": target_countries}})
    fb_url = f"https://graph.facebook.com/v21.0/{FB_PAGE_ID}/photos"
    r_fb = requests.post(
        fb_url,
        data={"url": post_url, "message": fb_msg, "feed_targeting": targeting, "access_token": FB_ACCESS_TOKEN},
        timeout=30
    )
    print("Facebook:", r_fb.status_code, r_fb.text)

    fb_post_id = None
    if r_fb.status_code == 200:
        fb_data = r_fb.json()
        fb_post_id = fb_data.get("post_id") or fb_data.get("id")

    if fb_post_id:
        print("Waiting 5 minutes before posting the first comment...")
        time.sleep(300)
        comment_text = build_first_comment(row["brand_name"], row["code"])
        try:
            fb_comment_url = f"https://graph.facebook.com/v21.0/{fb_post_id}/comments"
            r_fb_c = requests.post(
                fb_comment_url,
                data={"message": comment_text, "access_token": FB_ACCESS_TOKEN},
                timeout=30
            )
            print("Facebook First Comment:", r_fb_c.status_code, r_fb_c.text)
        except Exception as e:
            print("Facebook Comment Error:", str(e))

        print("Waiting 2 more minutes (7 minutes total after post) before publishing Story...")
        time.sleep(120)
    else:
        print("Waiting 7 minutes before publishing Story...")
        time.sleep(420)

    publish_fb_story(story_url)


if __name__ == "__main__":
    is_manual_test = os.getenv("TEST_NOW", "false").lower() == "true"
    log_data = load_log()
    now_ts = int(time.time())
    last_ts = int(log_data.get("last_post_ts", 0))

    if not is_manual_test and (now_ts - last_ts) < (MIN_HOURS_BETWEEN_POSTS * 3600):
        print("Duplicate trigger blocked: a post was already published recently.")
        exit(0)

    if not is_manual_test:
        delay_seconds = random.randint(60, 1500)
        print(f"Cron-job run: waiting {delay_seconds // 60}m {delay_seconds % 60}s for natural timing...")
        time.sleep(delay_seconds)
        log_data = load_log()

    all_designs = collect_all_eligible_designs()
    print(f"Total active designs found: {len(all_designs)} | Already posted in current cycle: {len(log_data['posted_images'])}")

    brand_row, selected_image = pick_next_design(
        all_designs,
        log_data["posted_images"],
        log_data["last_brand"]
    )

    if not brand_row and all_designs and log_data["posted_images"]:
        print("All uploaded designs have been published! Starting a brand-new cycle...")
        log_data["posted_images"] = []
        brand_row, selected_image = pick_next_design(
            all_designs,
            [],
            log_data["last_brand"]
        )

    if not brand_row:
        print("No eligible brands with designs found.")
    else:
        print("Publishing:", brand_row["brand_name"], "| Design:", selected_image)
        post_img_path, story_img_path = prepare_clean_images(selected_image)
        hosted_post_url = upload_to_imgbb(post_img_path)
        hosted_story_url = upload_to_imgbb(story_img_path)

        post_text = generate_marketing_copy(brand_row)
        publish_facebook_flow(hosted_post_url, hosted_story_url, post_text, brand_row)

        log_data["posted_images"].append(selected_image)
        log_data["last_brand"] = brand_row["brand_name"]
        log_data["last_post_ts"] = int(time.time())
        save_log(log_data)
