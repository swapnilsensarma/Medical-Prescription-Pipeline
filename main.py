import csv
import os
import re
import cv2 as cv
import numpy as np
from fastapi import FastAPI, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
import easyocr
from rapidfuzz import process, fuzz
import mysql.connector

app = FastAPI(title="Prescription Pipeline API")

app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_credentials=True,
    allow_methods=["*"], allow_headers=["*"]
)


def get_db_connection():
    """Establishes connection to the local MySQL database."""
    return mysql.connector.connect(
        host="localhost",
        user="root",
        password="password",
        database="medicines",
        connection_timeout=1
    )


# Load medicines into memory (MySQL primary, CSV automatic fallback)
print("Initializing System...")
csv_medicine_lookup = {}
use_csv_fallback = False

try:
    db_conn = get_db_connection()
    db_cursor = db_conn.cursor()
    db_cursor.execute("SELECT name FROM medicines")
    real_medicine_db = [row[0] for row in db_cursor.fetchall()]
    db_cursor.close()
    db_conn.close()
    print(f"Connected to MySQL ({len(real_medicine_db)} medicines loaded).")
except Exception as db_err:
    print(f"MySQL unavailable ({db_err}). Switching to CSV fallback...")
    use_csv_fallback = True
    csv_path = os.path.join(os.path.dirname(__file__), "pharmacy_database_final.csv")
    with open(csv_path, mode="r", encoding="utf-8", errors="ignore") as f:
        reader_csv = csv.DictReader(f)
        for row in reader_csv:
            med_name = (row.get("name") or "").strip()
            if med_name:
                try:
                    price_val = float(row.get("price") or 0)
                except ValueError:
                    price_val = 0.0
                csv_medicine_lookup[med_name.lower()] = {
                    "name": med_name,
                    "price": price_val,
                    "substitute0": (row.get("substitute0") or "").strip(),
                    "substitute1": (row.get("substitute1") or "").strip(),
                    "substitute2": (row.get("substitute2") or "").strip(),
                }
    real_medicine_db = [item["name"] for item in csv_medicine_lookup.values()]
    print(f"Loaded {len(real_medicine_db)} medicines from pharmacy_database_final.csv.")

reader = easyocr.Reader(['en'], gpu=False)
print("System Ready.")


@app.get("/")
async def serve_frontend():
    """Serves the Tailwind CSS frontend UI."""
    return FileResponse(os.path.join(os.path.dirname(__file__), "index.html"))


def clean_image_for_api(image_bytes):
    """Upscales small images and enhances contrast for handwritten & printed OCR."""
    nparr = np.frombuffer(image_bytes, np.uint8)
    img = cv.imdecode(nparr, cv.IMREAD_COLOR)
    h, w = img.shape[:2]
    scale = max(2.0, 1600.0 / max(w, 1))
    img = cv.resize(img, None, fx=scale, fy=scale, interpolation=cv.INTER_CUBIC)
    gray = cv.cvtColor(img, cv.COLOR_BGR2GRAY)
    clahe = cv.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    enhanced = clahe.apply(gray)
    blurred = cv.GaussianBlur(enhanced, (3, 3), 0)
    thresh = cv.adaptiveThreshold(
        blurred, 255, cv.ADAPTIVE_THRESH_GAUSSIAN_C, cv.THRESH_BINARY, 25, 11)
    return enhanced, thresh



def fuzzy_match_medicine(ocr_text, database):
    """Performs whole-word fuzzy matching against the medicines database."""
    cleaned_ocr_text = re.sub(r'[^a-zA-Z0-9\s]', '', ocr_text).strip()
    just_letters = re.sub(r'[^a-zA-Z]', '', cleaned_ocr_text)
    if len(just_letters) < 4:
        return None, 0.0

    result = process.extractOne(
        cleaned_ocr_text, database, scorer=fuzz.token_set_ratio)
    if not result:
        return None, 0.0
    return result.__getitem__(0), result.__getitem__(1)




def get_medicine_details(brand_name):
    """Queries MySQL (or CSV fallback) for the verified medicine's price and substitutes."""
    if use_csv_fallback:
        med_data = csv_medicine_lookup.get(brand_name.lower())
        if not med_data:
            return None, []
        original_price = med_data["price"]
        subs = [med_data["substitute0"], med_data["substitute1"], med_data["substitute2"]]
        alternatives = []
        for s in subs:
            if s:
                sub_entry = csv_medicine_lookup.get(s.lower())
                if sub_entry:
                    sub_price = sub_entry["price"]
                    alternatives.append({
                        "name": sub_entry["name"],
                        "price": sub_price,
                        "savings": round(original_price - sub_price, 2) if original_price > sub_price else 0
                    })
        return original_price, alternatives

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    cursor.execute(
        "SELECT price, substitute0, substitute1, substitute2 FROM medicines WHERE name = %s LIMIT 1",
        (brand_name,)
    )
    med_data = cursor.fetchone()

    if not med_data:
        cursor.close()
        conn.close()
        return None, []

    original_price = med_data['price']
    subs = [med_data['substitute0'], med_data['substitute1'], med_data['substitute2']]
    valid_subs = [s for s in subs if s and s.strip()]
    alternatives = []

    if valid_subs:
        format_strings = ','.join(['%s'] * len(valid_subs))
        query = f"SELECT name, price FROM medicines WHERE name IN ({format_strings})"
        cursor.execute(query, tuple(valid_subs))

        for row in cursor.fetchall():
            alternatives.append({
                "name": row['name'],
                "price": row['price'],
                "savings": round(original_price - row['price'], 2) if original_price > row['price'] else 0
            })

    cursor.close()
    conn.close()
    return original_price, alternatives


@app.post("/process-prescription/")
async def process_prescription(file: UploadFile = File(...)):
    """Extracts all valid medicine lines from a prescription image."""
    try:
        image_bytes = await file.read()
        enhanced_img, _ = clean_image_for_api(image_bytes)

        # Single pass on enhanced grayscale so 3 lines = max 3 medicines
        raw_text_list = reader.readtext(enhanced_img, detail=0, paragraph=False)
        

        matched_medicines = {}
        highest_seen_confidence = 0.0

        for messy_line in raw_text_list:
            messy_lower = messy_line.lower()

            generic_words = [
                'tablet', 'tablets', 'tab', 'tabs', 'capsule', 'capsules',
                'cap', 'caps', 'syrup', 'syr', 'mg', 'ml', 'mcg', 'gm',
                'liquid', 'drop', 'drops', 'rx', 'bd', 'tid', 'qid', 'od',
                'hs', 'sos', 'stat', 'po', 'iv', 'im',
                'take', 'daily', 'twice', 'thrice', 'after', 'before',
                'food', 'morning', 'night', 'hours', 'days', 'day', 'at', 'for'
            ]
            cleaned_line = messy_lower
            # Separate attached units like "100mg" -> "100 mg" before stripping
            for word in generic_words:
                cleaned_line = re.sub(rf'\b{word}\b', '', cleaned_line)

            cleaned_line = re.sub(r'\b[1-9]\b', '', cleaned_line)
            cleaned_line = re.sub(r'\s+', ' ', cleaned_line).strip()
            just_letters = re.sub(r'[^a-zA-Z]', '', cleaned_line)
            if len(just_letters) < 4:
                continue

            # Match the cleaned prescription line directly (1 line -> max 1 medicine)
            line_best_match, line_best_conf = fuzzy_match_medicine(
                cleaned_line, real_medicine_db)
            if line_best_conf > highest_seen_confidence:
                highest_seen_confidence = line_best_conf


            # Save every distinct medicine that clears the 78.0 confidence threshold
            if line_best_match and line_best_conf >= 78.0:
                med_key = line_best_match.lower()
                existing = matched_medicines.get(med_key)
                if not existing or line_best_conf > existing.get("confidence_score", 0):
                    original_price, alternatives = get_medicine_details(line_best_match)
                    matched_medicines[med_key] = {
                        "verified_medicine": line_best_match,
                        "original_price": original_price,
                        "confidence_score": round(line_best_conf, 2),
                        "cheaper_alternatives": alternatives
                    }

        results_list = sorted(
            matched_medicines.values(),
            key=lambda x: x.get("confidence_score", 0),
            reverse=True
        )

        if results_list:
            return {
                "status": "success",
                "count": len(results_list),
                "results": results_list
            }
        else:
            return {
                "status": "warning",
                "results": [],
                "confidence_score": round(highest_seen_confidence, 2),
                "message": "Handwriting too messy or medicines not recognized."
            }

    except Exception as e:
        return {"status": "error", "message": str(e)}

