import os
import random
import string
from datetime import datetime, timezone
from typing import Optional, List
import psycopg2
from psycopg2.extras import RealDictCursor
from fastapi import FastAPI, Depends, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from telegram_init_data import validate, parse
from contextlib import asynccontextmanager

BOT_TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")

# --- Модели данных ---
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

class CategoryCreate(BaseModel):
    type: str
    name: str
    color: str

class LimitSet(BaseModel):
    category: str
    amount: float

# --- Инициализация БД ---
def init_db():
    conn = psycopg2.connect(DATABASE_URL)
    conn.autocommit = True
    cur = conn.cursor()
    
    # Таблица пользователей
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            telegram_id BIGINT PRIMARY KEY,
            username VARCHAR(255),
            first_name VARCHAR(255),
            referral_code VARCHAR(20) UNIQUE NOT NULL,
            referred_by BIGINT,
            coins INT DEFAULT 0,
            first_launch TIMESTAMPTZ DEFAULT NOW(),
            test_mode BOOLEAN DEFAULT FALSE,
            unlocked_achievements JSONB DEFAULT '[]',
            purchases JSONB DEFAULT '[]',
            disabled_features JSONB DEFAULT '[]'
        );
    """)
    
    # Таблица операций
    cur.execute("""
        CREATE TABLE IF NOT EXISTS operations (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT REFERENCES users(telegram_id) ON DELETE CASCADE,
            type VARCHAR(10) NOT NULL,
            amount NUMERIC(12, 2) NOT NULL,
            category VARCHAR(100),
            operation_date TIMESTAMPTZ NOT NULL
        );
    """)
    
    # Таблица настроек (категории, лимиты)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_settings (
            user_id BIGINT PRIMARY KEY REFERENCES users(telegram_id) ON DELETE CASCADE,
            categories JSONB DEFAULT '{}',
            limits JSONB DEFAULT '{}'
        );
    """)
    
    # Таблица промокодов
    cur.execute("""
        CREATE TABLE IF NOT EXISTS used_promos (
            user_id BIGINT REFERENCES users(telegram_id) ON DELETE CASCADE,
            promo_code VARCHAR(50) NOT NULL,
            PRIMARY KEY (user_id, promo_code)
        );
    """)
    cur.close()
    conn.close()

@asynccontextmanager
async def lifespan(app: FastAPI):
    # При старте сервера создаем таблицы
    init_db()
    yield

app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], # Для продакшена лучше указать точный домен
    allow_methods=["*"],
    allow_headers=["*"],
)

def get_db():
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
    try:
        yield conn
    finally:
        conn.close()

def get_current_user(authorization: str = Header(None), db=Depends(get_db)):
    if not authorization or not authorization.startswith("Tg "):
        raise HTTPException(status_code=401, detail="Missing auth")
    init_data = authorization[4:]
    try:
        validate(init_data, BOT_TOKEN)
        parsed = parse(init_data)
        user_data = parsed.get("user")
        if not user_data:
            print("ОШИБКА: В данных нет объекта 'user'")
            raise Exception("No user data")
    except Exception as e:
        # ЭТА СТРОКА ВЫВЕДЕТ ПРИЧИНУ В ЛОГИ RAILWAY
        print(f"ОШИБКА ВАЛИДАЦИИ INIT DATA: {str(e)}") 
        raise HTTPException(status_code=401, detail="Invalid init data")
    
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
        # Создаем настройки по умолчанию для нового юзера
        cur.execute("INSERT INTO user_settings (user_id) VALUES (%s)", (telegram_id,))
        db.commit()
    
    return user

# --- Вспомогательная логика проверки достижений ---
ACHIEVEMENTS = {
    'first_op': {'reward': 10, 'target': 1},
    'ten_ops': {'reward': 25, 'target': 10},
    'fifty_ops': {'reward': 100, 'target': 50},
    'first_income': {'reward': 10, 'target': 1},
    'first_expense': {'reward': 10, 'target': 1},
    'secret_night_owl': {'reward': 50, 'target': 1},
    'secret_big_spender': {'reward': 75, 'target': 1},
}

def check_achievements(db, user):
    # Эта функция вызывается после добавления операции
    telegram_id = user["telegram_id"]
    cur = db.cursor()
    cur.execute("SELECT * FROM operations WHERE user_id = %s", (telegram_id,))
    ops = cur.fetchall()
    
    # Считаем статистику (защита от накрутки: берем только те, что новее first_launch)
    first_launch = user["first_launch"]
    valid_ops = [o for o in ops if o["operation_date"] >= first_launch]
    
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
    
    # Логика проверки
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
            coins_earned += ACHIEVEMENTS[ach_id]['reward']
            
    if newly_unlocked:
        cur.execute(
            "UPDATE users SET unlocked_achievements = %s, coins = coins + %s WHERE telegram_id = %s",
            (psycopg2.extras.Json(unlocked), coins_earned, telegram_id)
        )
        db.commit()
    return newly_unlocked

# --- Эндпоинты ---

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
    cur.execute("UPDATE users SET coins = coins - %s, purchases = %s WHERE telegram_id = %s", 
                (price, psycopg2.extras.Json(purchases), user["telegram_id"]))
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
    cur.execute("UPDATE users SET disabled_features = %s WHERE telegram_id = %s", 
                (psycopg2.extras.Json(disabled), user["telegram_id"]))
    db.commit()
    return {"status": "ok"}

@app.post("/api/settings/category")
def add_category(data: CategoryCreate, user=Depends(get_current_user), db=Depends(get_db)):
    cur = db.cursor()
    cur.execute("SELECT categories FROM user_settings WHERE user_id = %s", (user["telegram_id"],))
    cats = cur.fetchone()["categories"] or {}
    if data.type not in cats: cats[data.type] = []
    cats[data.type].append({"name": data.name, "color": data.color})
    cur.execute("UPDATE user_settings SET categories = %s WHERE user_id = %s", (psycopg2.extras.Json(cats), user["telegram_id"]))
    db.commit()
    return {"status": "ok"}

@app.post("/api/settings/limit")
def set_limit(data: LimitSet, user=Depends(get_current_user), db=Depends(get_db)):
    cur = db.cursor()
    cur.execute("SELECT limits FROM user_settings WHERE user_id = %s", (user["telegram_id"],))
    limits = cur.fetchone()["limits"] or {}
    limits[data.category] = data.amount
    cur.execute("UPDATE user_settings SET limits = %s WHERE user_id = %s", (psycopg2.extras.Json(limits), user["telegram_id"]))
    db.commit()
    return {"status": "ok"}
