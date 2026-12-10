import os
import random
import string
import json
import hmac
import hashlib
from urllib.parse import parse_qsl
from datetime import datetime
import psycopg2
from psycopg2.extras import RealDictCursor
from fastapi import FastAPI, Depends, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from contextlib import asynccontextmanager

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip().strip('"').strip("'")
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

class OperationCreate(BaseModel):
    type: str
    amount: float
    category: str
    date: str

class ReferralApply(BaseModel):
    referral_code: str

class PromoApply(BaseModel):
    promo_code: str

class ShopBuy(BaseModel):
    item_id: str

class ShopToggle(BaseModel):
    item_id: str
    enable: bool

def init_db():
    if not DATABASE_URL: return
    conn = psycopg2.connect(DATABASE_URL)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            telegram_id BIGINT PRIMARY KEY, username VARCHAR(255), first_name VARCHAR(255),
            referral_code VARCHAR(20) UNIQUE NOT NULL, referred_by BIGINT, coins INT DEFAULT 0,
            first_launch TIMESTAMPTZ DEFAULT NOW(), test_mode BOOLEAN DEFAULT FALSE,
            unlocked_achievements JSONB DEFAULT '[]', purchases JSONB DEFAULT '[]', disabled_features JSONB DEFAULT '[]'
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS operations (
            id BIGSERIAL PRIMARY KEY, user_id BIGINT REFERENCES users(telegram_id) ON DELETE CASCADE,
            type VARCHAR(10) NOT NULL, amount NUMERIC(12, 2) NOT NULL, category VARCHAR(100), operation_date TIMESTAMPTZ NOT NULL
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_settings (
            user_id BIGINT PRIMARY KEY REFERENCES users(telegram_id) ON DELETE CASCADE,
            categories JSONB DEFAULT '{}', limits JSONB DEFAULT '{}'
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS used_promos (
            user_id BIGINT REFERENCES users(telegram_id) ON DELETE CASCADE, promo_code VARCHAR(50) NOT NULL,
            PRIMARY KEY (user_id, promo_code)
        );
    """)
    cur.close()
    conn.close()

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield

app = FastAPI(lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

def get_db():
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
    try: 
        yield conn
    finally: 
        conn.close()

# --- ИСПРАВЛЕННАЯ ВАЛИДАЦИЯ ---
def validate_telegram_data(init_data: str, bot_token: str):
    try:
        parsed_data = dict(parse_qsl(init_data))
        
        if "hash" not in parsed_data:
            return None
            
        received_hash = parsed_data.pop("hash")
        # Убираем поле signature, которое Telegram добавляет в новых версиях
        parsed_data.pop("signature", None)

        # Ключевой момент: приводим вложенные JSON-объекты к строгому формату Telegram
        data_check_parts = []
        for key, value in sorted(parsed_data.items()):
            if key in ["user", "chat", "sender", "receiver"]:
                try:
                    obj = json.loads(value)
                    # Жесткая сериализация без пробелов и с ASCII-кодированием
                    value = json.dumps(obj, separators=(',', ':'), ensure_ascii=True)
                except json.JSONDecodeError:
                    pass
            data_check_parts.append(f"{key}={value}")
            
        data_check_string = "\n".join(data_check_parts)
        
        # Вычисляем хеш
        secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
        calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()

        if calculated_hash == received_hash:
            return parsed_data
        else:
            print("❌ ХЕШ НЕ СОВПАЛ!")
            print(f"Строка проверки: {data_check_string}")
            return None
    except Exception as e:
        print(f"❌ ОШИБКА ВАЛИДАЦИИ: {e}")
        return None

def get_current_user(authorization: str = Header(None), db=Depends(get_db)):
    if not authorization or not authorization.startswith("Tg "):
        raise HTTPException(status_code=401, detail="Missing auth")
    init_data = authorization[4:]
    
    parsed_data = validate_telegram_data(init_data, BOT_TOKEN)
    if not parsed_data:
        raise HTTPException(status_code=401, detail="Invalid init data")
        
    user_data = json.loads(parsed_data.get("user", "{}"))
    if not user_data: 
        raise HTTPException(status_code=401, detail="No user")
    
    telegram_id = user_data["id"]
    cur = db.cursor()
    cur.execute("SELECT * FROM users WHERE telegram_id = %s", (telegram_id,))
    user = cur.fetchone()
    
    if not user:
        ref_code = "REF-" + "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
        cur.execute(
            "INSERT INTO users (telegram_id, username, first_name, referral_code) VALUES (%s, %s, %s, %s) RETURNING *",
            (telegram_id, user_data.get("username", ""), user_data.get("first_name", ""), ref_code)
        )
        user = cur.fetchone()
        cur.execute("INSERT INTO user_settings (user_id) VALUES (%s)", (telegram_id,))
        db.commit()
    return user

# --- Достижения ---
ACHIEVEMENTS = {
    'first_op': 10, 'ten_ops': 25, 'fifty_ops': 100, 
    'first_income': 10, 'first_expense': 10, 
    'secret_night_owl': 50, 'secret_big_spender': 75
}

def check_achievements(db, user):
    telegram_id = user["telegram_id"]
    cur = db.cursor()
    cur.execute("SELECT * FROM operations WHERE user_id = %s", (telegram_id,))
    ops = cur.fetchall()
    valid_ops = [o for o in ops if o["operation_date"] >= user["first_launch"]]
    
    stats = {
        'totalOps': len(valid_ops),
        'incomeCount': len([o for o in valid_ops if o['type'] == 'income']),
        'expenseCount': len([o for o in valid_ops if o['type'] == 'expense']),
        'hasNightOp': any(0 <= o['operation_date'].hour < 5 for o in valid_ops),
        'hasBigExpense': any(o['type'] == 'expense' and o['amount'] > 100000 for o in valid_ops)
    }
    
    unlocked = list(user["unlocked_achievements"])
    newly_unlocked = []
    coins_earned = 0
    
    checks = {
        'first_op': stats['totalOps'] >= 1, 
        'ten_ops': stats['totalOps'] >= 10, 
        'fifty_ops': stats['totalOps'] >= 50,
        'first_income': stats['incomeCount'] >= 1, 
        'first_expense': stats['expenseCount'] >= 1,
        'secret_night_owl': stats['hasNightOp'], 
        'secret_big_spender': stats['hasBigExpense']
    }
    
    for ach_id, condition in checks.items():
        if condition and ach_id not in unlocked:
            unlocked.append(ach_id)
            newly_unlocked.append(ach_id)
            coins_earned += ACHIEVEMENTS[ach_id]
            
    if newly_unlocked:
        cur.execute(
            "UPDATE users SET unlocked_achievements = %s, coins = coins + %s WHERE telegram_id = %s",
            (psycopg2.extras.Json(unlocked), coins_earned, telegram_id)
        )
        db.commit()
    return newly_unlocked

# --- API Эндпоинты ---
@app.get("/api/me")
def get_me(user=Depends(get_current_user), db=Depends(get_db)):
    cur = db.cursor()
    cur.execute("SELECT * FROM user_settings WHERE user_id = %s", (user["telegram_id"],))
    settings = cur.fetchone()
    return {"user": user, "settings": settings}

@app.get("/api/operations")
def get_operations(user=Depends(get_current_user), db=Depends(get_db)):
    cur = db.cursor()
    cur.execute("SELECT * FROM operations WHERE user_id = %s ORDER BY operation_date DESC", (user["telegram_id"],))
    return {"operations": cur.fetchall()}

@app.post("/api/operations")
def add_operation(op: OperationCreate, user=Depends(get_current_user), db=Depends(get_db)):
    cur = db.cursor()
    op_date = datetime.fromisoformat(op.date.replace("Z", "+00:00"))
    cur.execute(
        "INSERT INTO operations (user_id, type, amount, category, operation_date) VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (user["telegram_id"], op.type, op.amount, op.category, op_date)
    )
    new_id = cur.fetchone()["id"]
    db.commit()
    newly = check_achievements(db, user)
    return {"status": "ok", "id": new_id, "new_achievements": newly}

@app.delete("/api/operations/{op_id}")
def delete_operation(op_id: int, user=Depends(get_current_user), db=Depends(get_db)):
    cur = db.cursor()
    cur.execute("DELETE FROM operations WHERE id = %s AND user_id = %s", (op_id, user["telegram_id"]))
    db.commit()
    return {"status": "ok"}

@app.post("/api/referral")
def apply_referral(data: ReferralApply, user=Depends(get_current_user), db=Depends(get_db)):
    if user["referred_by"] is not None: 
        raise HTTPException(status_code=400, detail="Вы уже использовали реферальный код")
    cur = db.cursor()
    cur.execute("SELECT * FROM users WHERE referral_code = %s", (data.referral_code.upper(),))
    referrer = cur.fetchone()
    if not referrer or referrer["telegram_id"] == user["telegram_id"]: 
        raise HTTPException(status_code=400, detail="Неверный код")
        
    cur.execute("UPDATE users SET coins = coins + 50 WHERE telegram_id = %s", (referrer["telegram_id"],))
    cur.execute("UPDATE users SET coins = coins + 50, referred_by = %s WHERE telegram_id = %s", (referrer["telegram_id"], user["telegram_id"]))
    db.commit()
    return {"status": "ok", "message": "Вы и ваш друг получили по 50 монет!"}

@app.post("/api/promo")
def apply_promo(data: PromoApply, user=Depends(get_current_user), db=Depends(get_db)):
    code = data.promo_code.strip()
    cur = db.cursor()
    cur.execute("SELECT 1 FROM used_promos WHERE user_id = %s AND promo_code = %s", (user["telegram_id"], code))
    if cur.fetchone(): 
        raise HTTPException(status_code=400, detail="Промокод уже использован")
        
    if code == 'LeKsDevelopment!1StarWars':
        cur.execute("UPDATE users SET test_mode = TRUE WHERE telegram_id = %s", (user["telegram_id"],))
        db.commit()
        return {"status": "ok", "type": "test_mode"}
    elif code == 'WELCOME50':
        cur.execute("UPDATE users SET coins = coins + 50 WHERE telegram_id = %s", (user["telegram_id"],))
        cur.execute("INSERT INTO used_promos (user_id, promo_code) VALUES (%s, %s)", (user["telegram_id"], code))
        db.commit()
        return {"status": "ok", "type": "coins"}
    else: 
        raise HTTPException(status_code=400, detail="Неверный промокод")

@app.post("/api/shop/buy")
def buy_item(data: ShopBuy, user=Depends(get_current_user), db=Depends(get_db)):
    prices = {'dark_theme': 50, 'gold_frame': 100, 'hide_balance': 80, 'pro_badge': 200, 'coin_rain': 150}
    price = prices.get(data.item_id)
    if not price or user["coins"] < price: 
        raise HTTPException(status_code=400, detail="Недостаточно монет")
        
    purchases = list(user["purchases"])
    if data.item_id not in purchases: 
        purchases.append(data.item_id)
        
    cur = db.cursor()
    cur.execute(
        "UPDATE users SET coins = coins - %s, purchases = %s WHERE telegram_id = %s", 
        (price, psycopg2.extras.Json(purchases), user["telegram_id"])
    )
    db.commit()
    return {"status": "ok"}

@app.post("/api/shop/toggle")
def toggle_item(data: ShopToggle, user=Depends(get_current_user), db=Depends(get_db)):
    disabled = list(user["disabled_features"])
    if data.enable and data.item_id in disabled: 
        disabled.remove(data.item_id)
    elif not data.enable and data.item_id not in disabled: 
        disabled.append(data.item_id)
        
    cur = db.cursor()
    cur.execute(
        "UPDATE users SET disabled_features = %s WHERE telegram_id = %s", 
        (psycopg2.extras.Json(disabled), user["telegram_id"])
    )
    db.commit()
    return {"status": "ok"}
