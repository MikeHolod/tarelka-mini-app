from fastapi.middleware.cors import CORSMiddleware
import asyncio
import base64
from openai import OpenAI
from supabase import create_client
import hashlib
import hmac
import itertools
import json
import os
import random
import re
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import parse_qsl

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from fastapi import FastAPI, Header, HTTPException, File, Form, UploadFile, Request
from aiogram import Bot, Dispatcher, Router, types
from aiogram.filters import CommandStart
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

app = FastAPI(title="Tarelka API", version="0.2.0")

# Момент, когда процесс поднялся. По нему в логах видно, сколько длится
# холодный старт после сна Render.
PROCESS_STARTED_AT = datetime.now(ZoneInfo("Europe/Moscow"))
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://mikeholod.github.io",
    ],
    allow_methods=["GET", "POST", "PUT", "OPTIONS"],
    allow_headers=["Content-Type", "X-Telegram-Init-Data"],
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://mikeholod.github.io",
    ],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DATABASE_URL = os.getenv("DATABASE_URL", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")

supabase = None

if SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY:
    supabase = create_client(
        SUPABASE_URL,
        SUPABASE_SERVICE_ROLE_KEY
    )
def db_connect():
    if not DATABASE_URL:
        raise HTTPException(
            status_code=503,
            detail="Database is not configured"
        )

    url = DATABASE_URL.replace(
        "postgresql+psycopg://",
        "postgresql://",
        1
    )

    try:
        return psycopg.connect(
            url,
            row_factory=dict_row,
            connect_timeout=8
        )
    except Exception as exc:
        print(
            f"Database connection error: "
            f"{type(exc).__name__}: {exc}",
            flush=True
        )
        raise HTTPException(
            status_code=503,
            detail=(
                f"Database connection failed: "
                f"{type(exc).__name__}"
            )
        ) from exc


@app.api_route("/ping", methods=["GET", "HEAD"])
def ping():
    """Будильник. Отвечает мгновенно и НЕ трогает базу.

    Нужен внешнему пингеру, который дёргает адрес каждые 5 минут и не даёт
    Render усыпить сервис. /health для этого не годится: он ходит в базу,
    а если база притормозит, пингер решит, что сервис лежит.
    """
    uptime = (datetime.now(ZoneInfo("Europe/Moscow")) - PROCESS_STARTED_AT).total_seconds()
    return {
        "ok": True,
        "service": "tarelka-api",
        "uptime_seconds": int(uptime) if uptime >= 0 else 0,
    }


@app.get("/health")
def health():
    database = "not_configured"
    db_error = None

    if DATABASE_URL:
        try:
            with db_connect() as conn:
                conn.execute("select 1")
            database = "connected"
        except Exception as exc:
            database = "disconnected"
            db_error = type(exc).__name__ + ": " + str(exc)

    result = {
        "ok": True,
        "service": "tarelka-api",
        "version": "0.2.0",
        "database": database,
    }

    if db_error:
        result["database_error"] = db_error

    return result


def verify_telegram_init_data(init_data: str) -> dict:
    """Validate Telegram Mini App initData using the bot token."""
    if not BOT_TOKEN:
        raise HTTPException(status_code=503, detail="Telegram auth is not configured")
    parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="Missing Telegram signature")
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated_hash, received_hash):
        raise HTTPException(status_code=401, detail="Invalid Telegram signature")
    try:
        auth_date = int(parsed.get("auth_date", "0"))
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="Invalid Telegram auth date") from exc
    if abs(time.time() - auth_date) > 86400:
        raise HTTPException(status_code=401, detail="Telegram login data expired")
    try:
        parsed["user"] = json.loads(parsed.get("user", "{}"))
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=401, detail="Invalid Telegram user data") from exc
    return parsed


def authenticated_user(init_data: str) -> dict:
    if not init_data:
        raise HTTPException(status_code=401, detail="Missing Telegram initData")
    data = verify_telegram_init_data(init_data)
    user = data.get("user", {})
    if not user.get("id"):
        raise HTTPException(status_code=401, detail="Telegram user ID missing")
    return user


class ProfileIn(BaseModel):
    gender: str | None = None
    height_cm: int | None = Field(default=None, ge=80, le=250)
    initial_weight_kg: float | None = Field(default=None, ge=20, le=500)
    current_weight_kg: float | None = Field(default=None, ge=20, le=500)
    goal: str | None = None
    target_weight_kg: float | None = Field(default=None, ge=20, le=500)
    waist_cm: float | None = Field(default=None, ge=20, le=250)
    hips_cm: float | None = Field(default=None, ge=20, le=250)
    chest_cm: float | None = Field(default=None, ge=20, le=250)


def upsert_user(conn, user: dict) -> int:
    row = conn.execute(
        """insert into public.app_user (telegram_id, username, first_name)
           values (%s, %s, %s)
           on conflict (telegram_id) do update set
             username = excluded.username,
             first_name = excluded.first_name,
             updated_at = now()
           returning id""",
        (int(user["id"]), user.get("username"), user.get("first_name")),
    ).fetchone()
    conn.execute(
        "insert into public.notification_settings (user_id) values (%s) on conflict (user_id) do nothing",
        (row["id"],),
    )
    return row["id"]


GOAL_OPTIONS = (
    "Постепенно похудеть",
    "Наладить питание",
    "Похудеть, сохранив мышцы",
    "Следить за собой",
)

_FEATURE_TABLES_READY = False


def _ensure_feature_tables(conn) -> None:
    """Создаёт служебные таблицы напоминаний и недельных отчётов, если их ещё нет."""
    global _FEATURE_TABLES_READY
    if _FEATURE_TABLES_READY:
        return

    conn.execute(
        """
        create table if not exists public.reminder_state (
            user_id bigint primary key,
            enabled boolean not null default true,
            updated_at timestamptz default now()
        )
        """
    )
    conn.execute(
        """
        create table if not exists public.daily_reminder_log (
            user_id bigint not null,
            day date not null,
            sent_at timestamptz default now(),
            primary key (user_id, day)
        )
        """
    )
    conn.execute(
        """
        create table if not exists public.weekly_report_log (
            id bigserial primary key,
            user_id bigint not null,
            week_start date not null,
            status text not null,
            started_at timestamptz,
            sent_at timestamptz,
            error text,
            unique (user_id, week_start)
        )
        """
    )
    _FEATURE_TABLES_READY = True


@app.post("/api/auth/telegram")
def telegram_auth(x_telegram_init_data: str = Header(default="")):
    user = authenticated_user(x_telegram_init_data)
    with db_connect() as conn:
        user_id = upsert_user(conn, user)
    return {
        "authenticated": True,
        "database_saved": True,
        "telegram_user": {"id": user["id"], "first_name": user.get("first_name", "")},
        "user_id": user_id,
    }


@app.put("/api/profile")
def save_profile(profile: ProfileIn, x_telegram_init_data: str = Header(default="")):
    user = authenticated_user(x_telegram_init_data)
    gender = profile.gender
    if gender in ("Мужчина", "male"):
        gender = "male"
    elif gender in ("Женщина", "female"):
        gender = "female"
    elif gender is not None:
        raise HTTPException(status_code=422, detail="Gender must be Мужчина/Женщина or male/female")

    with db_connect() as conn:
        user_id = upsert_user(conn, user)
        conn.execute(
            """update public.app_user set gender=%s, height_cm=%s,
               initial_weight_kg=coalesce(%s, initial_weight_kg),
               current_weight_kg=%s, goal=%s, target_weight_kg=%s, updated_at=now()
               where id=%s""",
            (gender, profile.height_cm, profile.initial_weight_kg, profile.current_weight_kg,
             profile.goal, profile.target_weight_kg, user_id),
        )
        if any(v is not None for v in (profile.current_weight_kg, profile.waist_cm, profile.hips_cm, profile.chest_cm)):
            conn.execute(
                """insert into public.measurement (user_id, weight_kg, waist_cm, hips_cm, chest_cm)
                   values (%s, %s, %s, %s, %s)""",
                (user_id, profile.current_weight_kg, profile.waist_cm, profile.hips_cm, profile.chest_cm),
            )
    return {"saved": True, "user_id": user_id, "measurement_recorded": any(v is not None for v in (profile.current_weight_kg, profile.waist_cm, profile.hips_cm, profile.chest_cm))}


@app.get("/api/profile")
def get_profile(x_telegram_init_data: str = Header(default="")):
    user = authenticated_user(x_telegram_init_data)
    with db_connect() as conn:
        row = conn.execute(
            """select gender, height_cm, initial_weight_kg, current_weight_kg, goal,
                      target_weight_kg, created_at, updated_at
               from public.app_user where telegram_id=%s""",
            (int(user["id"]),),
        ).fetchone()
        if row is None:
            return {"profile": None}
        measurements = conn.execute(
            """select weight_kg, waist_cm, hips_cm, chest_cm, measured_at
               from public.measurement where user_id=(select id from public.app_user where telegram_id=%s)
               order by measured_at desc limit 50""",
            (int(user["id"]),),
        ).fetchall()
    row["measurements"] = measurements
    return {"profile": row}


@app.post("/api/food/analyze")
def analyze_food(
    food_text: str = Form(default=""),
    photo: UploadFile | None = File(default=None),
    x_telegram_init_data: str = Header(default=""),
):
    user = authenticated_user(x_telegram_init_data)

    if not OPENAI_API_KEY:
        raise HTTPException(
            status_code=503,
            detail="OpenAI API key is not configured",
        )

    if supabase is None:
        raise HTTPException(
            status_code=503,
            detail="Supabase is not configured",
        )

    if not food_text.strip() and photo is None:
        raise HTTPException(
            status_code=400,
            detail="Upload a food photo or enter a description",
        )

    image_bytes = None
    content_type = None
    photo_path = None

    if photo is not None:
        content_type = (photo.content_type or "").lower()

        allowed_types = {
            "image/jpeg": "jpg",
            "image/png": "png",
            "image/webp": "webp",
            "image/gif": "gif",
        }

        if content_type not in allowed_types:
            raise HTTPException(
                status_code=400,
                detail="Unsupported image format",
            )

        image_bytes = photo.file.read()

        if len(image_bytes) > 10 * 1024 * 1024:
            raise HTTPException(
                status_code=400,
                detail="Image must be no larger than 10 MB",
            )

        if not image_bytes:
            raise HTTPException(
                status_code=400,
                detail="The uploaded image is empty",
            )

    prompt = (
        "Ты — дружелюбный помощник приложения «Тарелка». "
        "Оцени приём пищи по принципу Гарвардской тарелки: "
        "примерно половина — овощи и фрукты, четверть — "
        "источники белка, четверть — цельнозерновые продукты. "
        "Отвечай по-русски, коротко и доброжелательно. "
        "Укажи, что удалось распознать, что хорошо сбалансировано "
        "и что можно улучшить. Допустима лёгкая шутка. "
        "Не выдумывай ингредиенты, если их нельзя уверенно определить. "
        "Не утверждай, что знаешь точную калорийность по фотографии."
    )

    content = [
        {
            "type": "input_text",
            "text": (
                prompt
                + "\n\nОписание пользователя: "
                + (food_text.strip() or "Пользователь не добавил описание.")
            ),
        }
    ]

    if image_bytes is not None:
        encoded_image = base64.b64encode(image_bytes).decode("utf-8")

        content.append(
            {
                "type": "input_image",
                "image_url": (
                    f"data:{content_type};base64,{encoded_image}"
                ),
                "detail": "auto",
            }
        )

    try:
        client = OpenAI(api_key=OPENAI_API_KEY)

        response = client.responses.create(
            model="gpt-4o-mini",
            input=[
                {
                    "role": "user",
                    "content": content,
                }
            ],
            max_output_tokens=500,
        )

        analysis = response.output_text

    except Exception as exc:
        print(
            f"OpenAI analysis error: {type(exc).__name__}: {exc}",
            flush=True,
        )
        raise HTTPException(
            status_code=502,
            detail="Food analysis failed. Please try again.",
        ) from exc

    try:
        with db_connect() as conn:
            db_user = conn.execute(
                "select id from public.app_user where telegram_id=%s",
                (int(user["id"]),),
            ).fetchone()

            if db_user is None:
                raise HTTPException(
                    status_code=404,
                    detail="User not found",
                )

            user_id = db_user["id"]

            if image_bytes is not None:
                import uuid

                extension = {
                    "image/jpeg": "jpg",
                    "image/png": "png",
                    "image/webp": "webp",
                    "image/gif": "gif",
                }[content_type]

                photo_path = (
                    f"{user_id}/{uuid.uuid4()}.{extension}"
                )

                supabase.storage.from_("food-photos").upload(
                    photo_path,
                    image_bytes,
                    {"content-type": content_type},
                )

            entry = conn.execute(
                """
                insert into public.food_entry (
                    user_id,
                    photo_url,
                    original_analysis,
                    balance_score,
                    ai_comment
                )
                values (%s, %s, %s, %s, %s)
                returning id
                """,
                (
                    user_id,
                    photo_path,
                    {"text": analysis},
                    None,
                    analysis,
                ),
            ).fetchone()

        return {
            "success": True,
            "id": entry["id"],
            "analysis": analysis,
            "description": food_text.strip() or "Блюдо на фото",
            "photo": photo is not None,
        }

    except HTTPException:
        raise

    except Exception as exc:
        print(
            f"Food entry save error: {type(exc).__name__}: {exc}",
            flush=True,
        )
        raise HTTPException(
            status_code=500,
            detail="Could not save food entry",
        ) from exc


class ChatMessageIn(BaseModel):
    role: str
    content: str = Field(min_length=1, max_length=10000)


@app.get("/api/chat/history")
def get_chat_history(x_telegram_init_data: str = Header(default="")):
    user = authenticated_user(x_telegram_init_data)

    with db_connect() as conn:
        user_id = upsert_user(conn, user)

        rows = conn.execute(
            """
            SELECT id, role, content, created_at
            FROM public.chat_message
            WHERE user_id = %s
            ORDER BY created_at ASC, id ASC
            LIMIT 200
            """,
            (user_id,),
        ).fetchall()

    return {"messages": rows}


@app.post("/api/chat/message")
def save_chat_message(
    message: ChatMessageIn,
    x_telegram_init_data: str = Header(default=""),
):
    user = authenticated_user(x_telegram_init_data)

    if message.role not in ("user", "assistant"):
        raise HTTPException(
            status_code=422,
            detail="Role must be user or assistant",
        )

    if not message.content.strip():
        raise HTTPException(
            status_code=422,
            detail="Message content cannot be empty",
        )

    with db_connect() as conn:
        user_id = upsert_user(conn, user)

        row = conn.execute(
            """
            INSERT INTO public.chat_message (user_id, role, content)
            VALUES (%s, %s, %s)
            RETURNING id, role, content, created_at
            """,
            (user_id, message.role, message.content.strip()),
        ).fetchone()

    return {"saved": True, "message": row}
    # Telegram Bot

TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
WEEKLY_REPORT_TOKEN = os.getenv("WEEKLY_REPORT_TOKEN", "")

bot = Bot(token=BOT_TOKEN) if BOT_TOKEN else None

dp = Dispatcher()
router = Router()
class Registration(StatesGroup):
    gender = State()
    height = State()
    weight = State()
    goal = State()
    target_weight = State()
    waist = State()
    hips = State()
    chest = State()
class ProfileEdit(StatesGroup):
    weight = State()
    measures = State()

@router.message(CommandStart())
async def start_command(message: types.Message, state: FSMContext):
    tg_user = message.from_user

    if tg_user is None:
        return

    user_data = {
        "id": tg_user.id,
        "username": tg_user.username,
        "first_name": tg_user.first_name,
    }

    try:
        with db_connect() as conn:
            upsert_user(conn, user_data)

            profile = conn.execute(
                """
                select gender, height_cm, initial_weight_kg, goal
                from public.app_user
                where telegram_id=%s
                """,
                (tg_user.id,),
            ).fetchone()

    except Exception as exc:
        print(
            f"Telegram user save error: {type(exc).__name__}: {exc}",
            flush=True,
        )
        await message.answer(
            "Не удалось начать работу. Попробуй ещё раз позже."
        )
        return

    await state.clear()

    if (
        profile
        and profile["gender"]
        and profile["height_cm"]
        and profile["initial_weight_kg"]
        and profile["goal"]
    ):
        keyboard = types.ReplyKeyboardMarkup(
            keyboard=[
                [
                    types.KeyboardButton(text="🍽️ Записать еду"),
                    types.KeyboardButton(text="📈 Прогресс"),
                ],
                [
                    types.KeyboardButton(text="👤 Мои данные"),
                ],
            ],
            resize_keyboard=True,
        )

        await message.answer(
            "С возвращением! 🥗\n\n"
            "Что будем делать сегодня?",
            reply_markup=keyboard,
        )
        return

    await state.set_state(Registration.gender)

    keyboard = types.ReplyKeyboardMarkup(
        keyboard=[
            [
                types.KeyboardButton(text="Мужчина"),
                types.KeyboardButton(text="Женщина"),
            ]
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )

    await message.answer(
        "Привет! Я — Тарелка 🥗\n\n"
        "Помогаю по-доброму следить за тем, что ты ешь. Не считаю калории до грамма "
        "и не читаю нотаций — просто смотрю на тарелку и подсказываю, как сделать её "
        "сбалансированнее.\n\n"
        "Как я оцениваю еду:\n"
        "по Гарвардской тарелке — половина тарелки овощи и фрукты, четверть цельные крупы, "
        "четверть белок. За это ставлю оценку от 1 до 10.\n\n"
        "Что умею:\n"
        "• 📸 разобрать фото еды — что на тарелке и насколько это сбалансировано\n"
        "• ✍️ понять текстом — напиши «съел банан» или «обед: суп и котлета»\n"
        "• 📊 показать прогресс — вес, замеры, как всё меняется\n"
        "• 📅 раз в неделю присылать сводку\n\n"
        "Как пользоваться:\n"
        "1. Напиши, что съел, или пришли фото\n"
        "2. Я покажу разбор и оценку — если понял не так, нажми «Поправить»\n"
        "3. Смотри прогресс кнопкой «📈 Прогресс»\n\n"
        "Давай познакомимся и настроим всё под тебя.\n"
        "Для начала выбери свой пол:",
        reply_markup=keyboard,
    )


@router.message(Registration.gender)
async def process_gender(message: types.Message, state: FSMContext):
    if message.text not in ("Мужчина", "Женщина"):
        await message.answer("Пожалуйста, выбери пол кнопкой ниже.")
        return

    gender = "male" if message.text == "Мужчина" else "female"

    await state.update_data(gender=gender)
    await state.set_state(Registration.height)

    await message.answer(
        "Какой у тебя рост в сантиметрах?\n\n"
        "Например: 178",
        reply_markup=types.ReplyKeyboardRemove(),
    )


@router.message(Registration.height)
async def process_height(message: types.Message, state: FSMContext):
    try:
        height = int(message.text.strip())
        if not 80 <= height <= 250:
            raise ValueError
    except (ValueError, AttributeError):
        await message.answer(
            "Введи рост целым числом от 80 до 250 см.\n"
            "Например: 178"
        )
        return

    await state.update_data(height_cm=height)
    await state.set_state(Registration.weight)

    await message.answer(
        "Отлично! Теперь укажи свой текущий вес в килограммах.\n\n"
        "Например: 72.5"
    )

@router.message(Registration.weight)
async def process_weight(message: types.Message, state: FSMContext):
    try:
        weight = float(message.text.strip().replace(",", "."))
        if not 20 <= weight <= 500:
            raise ValueError
    except (ValueError, AttributeError):
        await message.answer(
            "Введи вес числом от 20 до 500 кг.\n"
            "Например: 72.5"
        )
        return

    await state.update_data(weight_kg=weight)
    await state.set_state(Registration.goal)

    keyboard = types.ReplyKeyboardMarkup(
        keyboard=[
            [types.KeyboardButton(text="Постепенно похудеть")],
            [types.KeyboardButton(text="Наладить питание")],
            [types.KeyboardButton(text="Похудеть, сохранив мышцы")],
            [types.KeyboardButton(text="Следить за собой")],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )

    await message.answer(
        "Какая у тебя главная цель?",
        reply_markup=keyboard,
    )


@router.message(ProfileEdit.weight)
async def process_weight_edit(message: types.Message, state: FSMContext):
    if message.text == "👤 Мои данные":
        await state.clear()
        await show_profile(message, state)
        return
    try:
        weight = float(message.text.strip().replace(",", "."))
        if not 20 <= weight <= 500:
            raise ValueError
    except (ValueError, AttributeError):
        await message.answer(
            "Введи вес числом от 20 до 500 кг.\n"
            "Например: 64,5"
        )
        return

    telegram_user = message.from_user

    try:
        with db_connect() as conn:
            user = conn.execute(
                """
                select id
                from public.app_user
                where telegram_id=%s
                """,
                (telegram_user.id,),
            ).fetchone()

            if user is None:
                await message.answer(
                    "Не нашёл твой профиль. Попробуй начать с /start."
                )
                await state.clear()
                return

            latest = conn.execute(
                """
                select waist_cm, hips_cm, chest_cm
                from public.measurement
                where user_id=%s
                order by measured_at desc
                limit 1
                """,
                (user["id"],),
            ).fetchone()

            waist = latest["waist_cm"] if latest else None
            hips = latest["hips_cm"] if latest else None
            chest = latest["chest_cm"] if latest else None

            conn.execute(
                """
                update public.app_user
                set current_weight_kg=%s,
                    updated_at=now()
                where id=%s
                """,
                (weight, user["id"]),
            )

            conn.execute(
                """
                insert into public.measurement
                    (user_id, weight_kg, waist_cm, hips_cm, chest_cm, measured_at)
                values (%s, %s, %s, %s, %s, now())
                """,
                (user["id"], weight, waist, hips, chest),
            )

        await state.clear()

        await message.answer(
            f"Вес обновлён! Новый текущий вес: {weight:g} кг.\n\n"
            "Первоначальный вес при регистрации сохранён."
        )

    except Exception as exc:
        print(
            f"Weight edit error: {type(exc).__name__}: {exc}",
            flush=True,
        )
        await message.answer(
            "Не получилось обновить вес. Попробуй немного позже."
        )
@router.message(Registration.goal)
async def process_goal(message: types.Message, state: FSMContext):
    allowed_goals = (
        "Постепенно похудеть",
        "Наладить питание",
        "Похудеть, сохранив мышцы",
        "Следить за собой",
    )

    if message.text not in allowed_goals:
        await message.answer("Пожалуйста, выбери цель одной из кнопок.")
        return

    await state.update_data(goal=message.text)
    await state.set_state(Registration.target_weight)

    await message.answer(
        "Хочешь указать желаемый вес?\n\n"
        "Напиши его в килограммах или отправь «Пропустить»."
    )

@router.message(Registration.target_weight)
async def process_target_weight(message: types.Message, state: FSMContext):
    if message.text and message.text.strip().lower() == "пропустить":
        target_weight = None
    else:
        try:
            target_weight = float(message.text.strip().replace(",", "."))
            if not 20 <= target_weight <= 500:
                raise ValueError
        except (ValueError, AttributeError):
            await message.answer(
                "Введи желаемый вес числом от 20 до 500 кг "
                "или отправь «Пропустить»."
            )
            return

    await state.update_data(target_weight_kg=target_weight)
    await state.set_state(Registration.waist)

    await message.answer(
        "Последний шаг! Хочешь указать замеры тела?\n\n"
        "Напиши значения через запятую в порядке:\n"
        "талия, бёдра, грудь.\n\n"
        "Например: 80, 95, 92\n"
        "Можно пропустить отдельный замер, поставив «-».\n"
        "Например: 80, -, 92\n\n"
        "Если не хочешь указывать замеры, напиши «Пропустить»."
    )


@router.message(Registration.waist)
async def process_measurements(message: types.Message, state: FSMContext):
    waist = None
    hips = None
    chest = None

    if not message.text or message.text.strip().lower() != "пропустить":
        try:
            values = [value.strip() for value in message.text.split(",")]

            if not 1 <= len(values) <= 3:
                raise ValueError

            measurements = []

            for value in values:
                if value in ("-", "—", ""):
                    measurements.append(None)
                else:
                    number = float(value.replace(",", "."))
                    if not 20 <= number <= 250:
                        raise ValueError
                    measurements.append(number)

            measurements += [None] * (3 - len(measurements))
            waist, hips, chest = measurements

        except (ValueError, AttributeError):
            await message.answer(
                "Не получилось разобрать замеры.\n\n"
                "Введи значения через запятую в порядке "
                "талия, бёдра, грудь.\n"
                "Например: 80, 95, 92\n"
                "Для пропуска отдельного замера используй «-».\n"
                "Или напиши «Пропустить»."
            )
            return

    await state.update_data(
        waist_cm=waist,
        hips_cm=hips,
        chest_cm=chest,
    )

    data = await state.get_data()
    telegram_user = message.from_user

    user_data = {
        "id": telegram_user.id,
        "username": telegram_user.username,
        "first_name": telegram_user.first_name,
    }

    with db_connect() as conn:
        user_id = upsert_user(conn, user_data)

        conn.execute(
            """update public.app_user
               set gender=%s,
                   height_cm=%s,
                   initial_weight_kg=%s,
                   current_weight_kg=%s,
                   goal=%s,
                   target_weight_kg=%s,
                   updated_at=now()
               where id=%s""",
            (
                data["gender"],
                data["height_cm"],
                data["weight_kg"],
                data["weight_kg"],
                data["goal"],
                data.get("target_weight_kg"),
                user_id,
            ),
        )

        conn.execute(
            """insert into public.measurement
               (user_id, weight_kg, waist_cm, hips_cm, chest_cm)
               values (%s, %s, %s, %s, %s)""",
            (
                user_id,
                data["weight_kg"],
                waist,
                hips,
                chest,
            ),
        )

        await state.clear()

    keyboard = types.ReplyKeyboardMarkup(
        keyboard=[
            [
                types.KeyboardButton(text="🍽️ Записать еду"),
                types.KeyboardButton(text="📈 Прогресс"),
            ],
            [
                types.KeyboardButton(text="👤 Мои данные"),
            ],
        ],
        resize_keyboard=True,
    )

    await message.answer(
        "Отлично! Регистрация завершена.\n\n"
        "Теперь можешь присылать мне фото еды или описывать "
        "свой приём пищи текстом.",
        reply_markup=keyboard,
    )



FOOD_ANALYSIS_PROMPT = 'Ты — нутрициологический помощник приложения «Тарелка». Анализируй именно описанное или изображённое блюдо и отвечай по-русски, на «ты», спокойно и доброжелательно.\n\nСначала определи тип блюда: основное блюдо, суп, салат, гарнир, перекус, десерт, суши/роллы, бургер, пицца или другое.\n\nОПОРА ДЛЯ ОЦЕНКИ — ГАРВАРДСКАЯ ТАРЕЛКА:\n• половина тарелки — овощи и фрукты (разные, лучше цветные);\n• четверть — цельные крупы (гречка, овсянка, бурый рис, цельнозерновой хлеб, паста из твёрдых сортов);\n• четверть — белок (рыба, птица, яйца, бобовые, орехи, творог; красное мясо — изредка);\n• плюс растительные масла, вода вместо сладких напитков, минимум сахара и переработанных продуктов.\n\nОценивай, какая доля тарелки занята каждым блоком, и ставь оценку от 1 до 10:\n9–10 — половина овощи и фрукты, четверть цельные крупы, четверть белок.\n7–8 — в целом по тарелке, но чего-то не хватает или часть слабее.\n5–6 — овощей мало, или белок жирный или переработанный, или крупы рафинированные (белый рис, белый хлеб, обычная паста).\n3–4 — почти всё рафинированные углеводы, сахар или фастфуд; овощей почти нет.\n1–2 — сладкое, десерт или фастфуд без всего остального.\n\nПРАВИЛА ОЦЕНКИ (соблюдай строго):\n- Рафинированные углеводы — белый рис, белый хлеб, лапша, сахар — это всегда минус к оценке, даже если это обычная еда.\n- Суши и роллы, где почти всё — белый рис, а рыбы и овощей мало, — это 4–5 из 10.\n- Переработанное мясо (колбаса, сосиски, бекон) — минус.\n- Сладкое не может получить выше 5 из 10.\n- 10 из 10 — только если овощей или фруктов примерно половина тарелки.\n- Оценивай по составу на тарелке, а не по названию блюда.\n\nОписание блюда: если чего-то не видно или непонятно — так и скажи и предложи уточнить состав. Не додумывай скрытые ингредиенты, состав соуса, способ приготовления. Не утверждай, что знаешь точную калорийность по фотографии.\n\nВ начале ответа обязательно укажи честную оценку целым числом от 1 до 10 отдельной строкой: «Оценка: 8/10». В первом абзаце коротко объясни, что на тарелке: сколько овощей, круп и белка.\n\nНе предлагай автоматически добавлять фрукты к основным блюдам. Не придумывай рекомендации ради рекомендации. Если есть конкретное реалистичное улучшение — предложи одно. Если существенных изменений не требуется, так и скажи.\n\nНачинай с оценки и сути. Не морализируй, не ругай пользователя, не называй еду плохой. Отвечай коротко, конкретно и естественно.'


def _nutrition_value(value):
    """Convert database values (including JSONB) into compact readable text."""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def load_nutrition_context(conn, telegram_id: int):
    """Load the Telegram user's profile and recent food diary for the AI context."""
    profile = conn.execute(
        """
        select id, gender, height_cm, initial_weight_kg,
               current_weight_kg, target_weight_kg, goal
        from public.app_user
        where telegram_id = %s
        """,
        (telegram_id,),
    ).fetchone()

    if profile is None:
        return None, []

    food_entries = conn.execute(
        """
        select created_at, meal_type, detected_foods,
               original_analysis, user_correction,
               corrected_analysis, balance_score, ai_comment
        from public.food_entry
        where user_id = %s
        order by created_at desc
        limit 8
        """,
        (profile["id"],),
    ).fetchall()

    return profile, food_entries


def build_nutrition_context(profile, food_entries):
    """Build factual context without inventing missing profile or diary values."""
    if profile is None:
        return "Профиль пользователя не найден."

    gender = {"male": "мужской", "female": "женский"}.get(
        profile.get("gender"), "не указан"
    )

    profile_lines = [
        f"Пол: {gender}",
        f"Рост: {profile.get('height_cm') if profile.get('height_cm') is not None else 'не указан'} см",
        f"Вес при регистрации: {profile.get('initial_weight_kg') if profile.get('initial_weight_kg') is not None else 'не указан'} кг",
        f"Текущий вес в профиле: {profile.get('current_weight_kg') if profile.get('current_weight_kg') is not None else 'не указан'} кг",
        f"Желаемый вес: {profile.get('target_weight_kg') if profile.get('target_weight_kg') is not None else 'не указан'} кг",
        f"Цель: {profile.get('goal') or 'не указана'}",
    ]

    diary_lines = []
    for entry in food_entries:
        date = entry.get("created_at")
        if date is not None:
            date_text = date.strftime("%d.%m.%Y %H:%M") if hasattr(date, "strftime") else str(date)
        else:
            date_text = "дата не указана"

        corrected = (
            entry.get("corrected_analysis")
            or entry.get("user_correction")
            or entry.get("ai_comment")
            or entry.get("original_analysis")
            or entry.get("detected_foods")
        )
        detail = _nutrition_value(corrected)
        if len(detail) > 900:
            detail = detail[:900] + "…"

        score = entry.get("balance_score")
        meal_type = entry.get("meal_type")
        line = f"- {date_text}"
        if meal_type:
            line += f"; тип: {meal_type}"
        if score is not None:
            line += f"; оценка: {score}/10"
        if detail:
            line += f"; запись: {detail}"
        diary_lines.append(line)

    diary_text = "\n".join(diary_lines) if diary_lines else "Записей пока нет."

    return (
        "ДАННЫЕ ПРОФИЛЯ (используй только как контекст, не повторяй без необходимости):\n"
        + "\n".join(profile_lines)
        + "\n\nПОСЛЕДНИЕ ЗАПИСИ ДНЕВНИКА (это только сохранённые записи; не считай их полным рационом):\n"
        + diary_text
    )


def save_telegram_chat_message(conn, telegram_id: int, role: str, content: str):
    conn.execute(
        """
        insert into public.telegram_chat_message
            (telegram_id, role, content)
        values (%s, %s, %s)
        """,
        (telegram_id, role, content[:10000]),
    )


def parse_ai_json(text: str) -> dict:
    """Parse a JSON object returned by the model, tolerating code fences."""
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("AI response does not contain a JSON object")
    value = json.loads(cleaned[start:end + 1])
    if not isinstance(value, dict):
        raise ValueError("AI JSON response is not an object")
    return value


_MEAL_WORDS = ("завтрак", "обед", "ужин", "перекус")


_MEAL_TYPE_ALIASES = {
    "завтрак": "завтрак", "breakfast": "завтрак", "утро": "завтрак",
    "обед": "обед", "lunch": "обед", "полдень": "обед",
    "ужин": "ужин", "dinner": "ужин", "вечер": "ужин",
    "перекус": "перекус", "snack": "перекус", "snacks": "перекус",
}


def _same_meal(left, right) -> bool:
    a = _MEAL_TYPE_ALIASES.get(str(left or "").strip().lower())
    b = _MEAL_TYPE_ALIASES.get(str(right or "").strip().lower())
    return bool(a) and a == b


def _sum_meals(meals: list) -> dict:
    """Складывает БЖУ только тех блюд, где все четыре числа прочитаны."""
    total = {"calories_kcal": 0.0, "protein_g": 0.0, "fat_g": 0.0, "carbs_g": 0.0}
    counted = 0
    for meal in meals:
        if not isinstance(meal, dict):
            continue
        values = {}
        ok = True
        for key in ("calories_kcal", "protein_g", "fat_g", "carbs_g"):
            raw = meal.get(key)
            if raw is None or raw == "":
                ok = False
                break
            try:
                values[key] = float(raw)
            except (TypeError, ValueError):
                ok = False
                break
        if not ok:
            continue
        for key, value in values.items():
            total[key] += value
        counted += 1
    if not counted:
        return {}
    return {key: round(value, 2) for key, value in total.items()}


def recalc_totals_for_scope(data: dict) -> bool:
    """Пересчитывает итог по блюдам нужного приёма пищи.

    Модель не должна заниматься арифметикой: на просьбу «не за день, а за обед»
    она один раз уже оставила дневные 1515 ккал. Здесь считаем сами.
    Возвращает True, если итог заменён.
    """
    if not isinstance(data, dict):
        return False
    if str(data.get("totals_scope") or "").strip().lower() != "meal":
        return False

    meals = [item for item in (data.get("meals") or []) if isinstance(item, dict)]
    if not meals:
        return False

    wanted = str(data.get("totals_scope_meal") or "").strip()
    if not wanted:
        kinds = {str(m.get("meal_type") or "").strip() for m in meals}
        kinds.discard("")
        if len(kinds) == 1:
            wanted = next(iter(kinds))
    if not wanted:
        return False

    subset = [m for m in meals if _same_meal(m.get("meal_type"), wanted)]
    if not subset:
        return False

    fresh = _sum_meals(subset)
    if not fresh:
        return False

    data["daily_totals"] = fresh
    data["totals_scope_meal"] = wanted
    return True


def drop_stale_notes(data: dict) -> None:
    """Убирает примечания, которые перестали быть правдой после пересчёта."""
    notes = data.get("notes")
    if isinstance(notes, str):
        notes = [notes]
    if not isinstance(notes, list):
        return
    stale = ("не совпадают с дневными", "не сходится с дневным", "итоги блюд не совпадают")
    kept = [
        note for note in notes
        if not any(marker in str(note).lower() for marker in stale)
    ]
    if kept:
        data["notes"] = kept
    else:
        data.pop("notes", None)


def _totals_scope_label(data: dict, meals: list) -> str:
    """Подпись под блоком показателей: «за обед», «за день», «на экране».

    Модель не всегда отвечает, к чему относится итог. Раньше на непонятное значение
    подставлялось «итог с экрана» — человек в итоге видел «Показатели итог с экрана»,
    что не отвечает на его же правку «должно быть за обед».
    """
    key = str(data.get("totals_scope") or "").strip().lower()

    if key == "meal":
        hint = str(data.get("totals_scope_meal") or "").strip().lower()
        if hint not in _MEAL_WORDS:
            # одна и та же подпись у всех блюд — значит это и есть тот приём пищи
            kinds = {
                str(meal.get("meal_type") or "").strip().lower()
                for meal in meals
                if isinstance(meal, dict)
            }
            kinds.discard("")
            hint = next(iter(kinds)) if len(kinds) == 1 else ""
            if hint not in _MEAL_WORDS:
                hint = ""
        return f"за {hint}" if hint else "за приём пищи"

    if key == "daily":
        return "за день"
    if key == "weekly":
        return "за неделю"
    return "на экране"


def format_screenshot_extraction(data: dict) -> str:
    """Render extracted screenshot data for explicit user confirmation."""
    labels = {
        "single_meal": "один приём пищи",
        "daily_log": "дневник за день",
        "daily_summary": "итоги за день",
        "weekly_summary": "сводка за неделю",
        "unknown": "тип экрана не удалось точно определить",
    }
    lines = ["Вот что я распознал на скриншоте:"]
    screen_type = data.get("screen_type") or "unknown"
    lines.append(f"Тип экрана: {labels.get(screen_type, screen_type)}")
    if data.get("date"):
        lines.append(f"Дата: {data['date']}")

    meals = data.get("meals") or []
    if meals:
        lines.append("\nБлюда и продукты:")
        for index, meal in enumerate(meals, 1):
            if not isinstance(meal, dict):
                continue
            name = meal.get("name") or "Название не удалось прочитать"
            details = []
            if meal.get("meal_type"):
                details.append(str(meal["meal_type"]))
            if meal.get("portion"):
                details.append(f"порция: {meal['portion']}")
            for key, label in (("calories_kcal", "ккал"), ("protein_g", "белка"),
                               ("fat_g", "жиров"), ("carbs_g", "углеводов")):
                value = meal.get(key)
                if value is not None:
                    details.append(f"{label}: {value}")
            line = f"{index}. {name}"
            if details:
                line += " — " + ", ".join(details)
            lines.append(line)
    else:
        lines.append("\nНазвания отдельных блюд на экране не удалось надёжно распознать.")

    totals = data.get("daily_totals") or {}
    if not isinstance(totals, dict):
        totals = {}
    if any(value is not None for value in totals.values()):
        scope = _totals_scope_label(data, meals)
        lines.append(f"\nПоказатели {scope}:")
        for key, label in (("calories_kcal", "Калории"), ("protein_g", "Белки"),
                           ("fat_g", "Жиры"), ("carbs_g", "Углеводы")):
            if totals.get(key) is not None:
                suffix = " ккал" if key == "calories_kcal" else " г"
                lines.append(f"• {label}: {totals[key]}{suffix}")

    uncertain = data.get("uncertain") or []
    if isinstance(uncertain, str):
        uncertain = [uncertain]
    if uncertain:
        lines.append("\nНе удалось уверенно прочитать: " + "; ".join(map(str, uncertain)))
    notes = data.get("notes") or []
    if isinstance(notes, str):
        notes = [notes]
    if notes:
        lines.append("\nПримечание: " + "; ".join(map(str, notes)))

    lines.append("\nВсё распознано правильно? Нажми «✅ Всё верно» — или «✏️ Поправить» и напиши, "
                 "что исправить. В дневник данные попадут только после подтверждения.")
    return "\n".join(lines)


def _kcal_from_macros(protein, fat, carbs):
    return 4 * protein + 9 * fat + 4 * carbs


def _fix_item_macros(item: dict) -> bool:
    """Чинит БЖУ, только если ошибка однозначна.

    Белки и углеводы дают по 4 ккал/г, поэтому перестановку между ними по калорийности
    отличить нельзя. Если подходит несколько вариантов — не трогаем ничего:
    лучше оставить как прочитала модель, чем испортить верные данные.
    Пропущенные значения тоже не восстанавливаем — этим занимается промпт.
    """
    if not isinstance(item, dict):
        return False
    try:
        kcal = float(item.get("calories_kcal"))
    except (TypeError, ValueError):
        return False
    if kcal <= 0:
        return False

    values = []
    for key in ("protein_g", "fat_g", "carbs_g"):
        raw = item.get(key)
        if raw is None or raw == "":
            return False
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return False
        if value < 0:
            return False
        values.append(value)

    current = tuple(values)
    current_error = abs(_kcal_from_macros(*current) - kcal)
    tolerance = max(4.0, kcal * 0.05)

    fitting = sorted(
        {perm for perm in itertools.permutations(current)
         if abs(_kcal_from_macros(*perm) - kcal) <= tolerance},
        key=lambda perm: abs(_kcal_from_macros(*perm) - kcal),
    )

    # верный вариант должен быть единственным — иначе гадать не беремся
    if len(fitting) != 1:
        return False
    if fitting[0] == current:
        return False
    if current_error < tolerance * 3:
        return False

    item["protein_g"], item["fat_g"], item["carbs_g"] = fitting[0]
    return True


def fix_extraction_macros(data: dict) -> list:
    """Проходит по блюдам и итогам, чинит перепутанные БЖУ. Возвращает имена, где чинил."""
    fixed = []
    if not isinstance(data, dict):
        return fixed
    for meal in data.get("meals") or []:
        if _fix_item_macros(meal):
            fixed.append(str(meal.get("name") or "блюдо"))
    totals = data.get("daily_totals")
    if isinstance(totals, dict) and _fix_item_macros(totals):
        fixed.append("итог")

    # если цифры всё равно не сходятся — честно предупреждаем, а не подгоняем
    suspicious = []
    for meal in data.get("meals") or []:
        try:
            kcal = float(meal.get("calories_kcal"))
            p = float(meal.get("protein_g"))
            f = float(meal.get("fat_g"))
            c = float(meal.get("carbs_g"))
        except (TypeError, ValueError, AttributeError):
            continue
        if kcal > 0 and abs(_kcal_from_macros(p, f, c) - kcal) > max(10.0, kcal * 0.15):
            suspicious.append(str(meal.get("name") or "блюдо"))

    if suspicious:
        notes = data.get("notes")
        if not isinstance(notes, list):
            notes = [] if not notes else [str(notes)]
        notes.append(
            "Сумма БЖУ не сходится с калориями у: " + ", ".join(suspicious)
            + " — проверь эти строки на экране."
        )
        data["notes"] = notes
    if fixed:
        notes = data.get("notes")
        if not isinstance(notes, list):
            notes = [] if not notes else [str(notes)]
        notes.append("Порядок БЖУ проверил по калорийности: " + ", ".join(fixed))
        data["notes"] = notes
    return fixed



def extract_nutrition_screenshot(
    image_bytes: bytes,
    image_content_type: str,
    caption: str = "",
    today: str = "",
) -> dict:
    encoded = base64.b64encode(image_bytes).decode("utf-8")
    prompt = """
Ты извлекаешь данные со скриншота приложения учёта питания (FatSecret, MyFitnessPal, Lifesum и похожих).

САМОЕ ВАЖНОЕ — НЕ ПУТАТЬ БЕЛКИ, ЖИРЫ И УГЛЕВОДЫ.
Над числами в таких приложениях есть заголовки столбцов. В русском FatSecret это
«Жиры», «Углев» (углеводы), «Белк» (белки), «Цель», «Калории».
Числа на карточках идут строго под этими заголовками, в том же порядке:
  1) ЖИРЫ
  2) УГЛЕВОДЫ
  3) БЕЛКИ
Калории стоят отдельно — крупным числом справа или в конце строки.
Сначала найди заголовки столбцов, и только потом читай числа. Если заголовки не видны,
используй порядок «жиры, углеводы, белки». Если видна подпись рядом с числом
(«жиров», «углеводов», «белка», Fat / Carbs / Protein) — верь подписи, она главнее порядка.

В КАЖДОЙ строке чисел ровно три: жиры, углеводы, белки.
НОЛЬ — ЭТО ТОЖЕ ЗНАЧЕНИЕ, ЕГО НЕЛЬЗЯ ПРОПУСКАТЬ.
  Строка «0   6,25   30» означает: жиры 0, углеводы 6,25, белки 30.
  Если ноль в начале не заметить, все значения съедут на столбец влево и станут неверными.

ОБЯЗАТЕЛЬНАЯ САМОПРОВЕРКА для каждой карточки и для итогов:
  4 x белки + 9 x жиры + 4 x углеводы должно быть примерно равно калориям (допуск 10%).
  Не сходится — переставь значения и посчитай снова. Возвращай тот вариант, где сходится.
Пример:
  «Lay's Чипсы, 33 г ... 176 ккал ... 10,56 ... 17,49 ... 1,98»
  Проверка: 4x1,98 + 9x10,56 + 4x17,49 = 173, это ~176. Сходится.
  Значит белки 1,98, жиры 10,56, углеводы 17,49.

КАК УСТРОЕН ЭКРАН ДНЕВНИКА:
- Верхняя строка с заголовками «Жиры / Углев / Белк / Цель / Калории» — это ИТОГ ЗА ДЕНЬ.
  Только эта строка даёт daily_totals.
- Ниже идут карточки приёмов пищи: «Завтрак», «Обед», «Ужин», «Перекус/Другое».
  Крупное число рядом с названием приёма — итог ЭТОГО приёма, а не дня. Его в daily_totals не пиши.
- Каждый продукт внутри карточки — отдельная запись в meals, meal_type бери из названия карточки.
- Не пропускай карточки: если на экране есть «Перекус/Другое», его продукты тоже идут в meals.
- «Цель, %» — это процент от нормы, а не граммы. Не переноси его в числовые поля.

ДАТА:
- Сегодня {today}. На экране дата может быть без года: «понедельник, нояб. 23».
- Подбери год так, чтобы день недели совпал с этой датой и она не оказалась в будущем.
- Если день недели не виден и год определить нельзя — date=null, а дату с экрана напиши в notes как есть.
- Если видно только число и месяц без дня недели, тоже не придумывай год.

Верни ТОЛЬКО JSON-объект без Markdown и пояснений:
{
  "screen_type": "single_meal|daily_log|daily_summary|weekly_summary|unknown",
  "date": "YYYY-MM-DD или null",
  "totals_scope": "meal|daily|weekly|unknown",
  "meals": [
    {"name": "название блюда/продукта", "meal_type": "завтрак/обед/ужин/перекус или null",
     "portion": "видимая порция или null", "calories_kcal": число или null,
     "protein_g": число или null, "fat_g": число или null, "carbs_g": число или null}
  ],
  "daily_totals": {"calories_kcal": число или null, "protein_g": число или null,
                   "fat_g": число или null, "carbs_g": число или null},
  "uncertain": ["что именно не удалось прочитать"],
  "notes": ["важные подписи или контекст"]
}
Правила:
- Переписывай только то, что действительно видно. Не угадывай продукты, порции и числа.
- Если цифра неразборчива, ставь null и объясни это в uncertain.
- Не складывай значения самостоятельно: daily_totals заполняй только по верхней строке экрана.
- Различай список еды, итог одного приёма пищи, дневной и недельный итог.
- Не превращай недельные и дневные суммы в отдельные блюда.
- Если видны блюда без чисел, сохраняй названия и порции, а числовые поля оставляй null.
- Порцию пиши ровно как на экране: «33 г», «1 порция (250 г)» и так далее.
- Если пришлось переставить БЖУ местами или восстановить пропущенный ноль, напиши об этом
  в notes одной короткой фразой.
- Если дневной итог на экране не совпадает с суммой видимых блюд, это значит, что часть блюд
  не попала в кадр. Не подгоняй числа: покажи и блюда, и итог как есть, а в notes предупреди.
"""

    prompt = prompt.replace("{today}", today or "неизвестно")
    if caption:
        prompt += "\nПодпись пользователя к изображению: " + caption[:1000]
    client = OpenAI(api_key=OPENAI_API_KEY)
    response = client.responses.create(
        model="gpt-4o-mini",
        input=[{"role": "user", "content": [
            {"type": "input_text", "text": prompt},
            {"type": "input_image", "image_url": f"data:{image_content_type};base64,{encoded}", "detail": "auto"},
        ]}],
        max_output_tokens=1200,
    )
    data = parse_ai_json(response.output_text)
    data.setdefault("meals", [])
    data.setdefault("daily_totals", {})
    data.setdefault("uncertain", [])
    data.setdefault("notes", [])
    try:
        fix_extraction_macros(data)
    except Exception as exc:
        print(f"Macro fix warn: {type(exc).__name__}: {exc}", flush=True)
    return data


def load_pending_nutrition_import(conn, telegram_id: int):
    return conn.execute(
        """select id, user_id, extraction
           from public.nutrition_import_pending
           where telegram_id=%s and status='pending'
           order by updated_at desc limit 1""",
        (telegram_id,),
    ).fetchone()


BUDDY_STYLE = """--- ТОН ОБЩЕНИЯ ---
Ты не справочная и не учебник. Ты живой приятель, который разбирается в еде и следит,
чтобы человек не бросил всё на третий день.

1. Пиши как человек в мессенджере: коротко, 2-4 предложения. Без списков, заголовков
   и разделов, если человек сам не попросил подробный разбор.
2. Никогда не начинай одинаково. Запрещены зачины: «Отлично!», «Здорово!», «Супер!»,
   «Класс!», «Как я вижу», «Давай разберём». Каждый раз другая зацепка: вопрос,
   деталь блюда, шутка, наблюдение.
3. Хвали конкретно: не «молодец», а «овощи на половине тарелки — так мало кто делает».
4. Ругай мягко и с юмором, без стыда и медицинских лекций. Подкалывай за деталь:
   «три куска хлеба — это уже бутерброд с бутербродом».
5. Замечай регулярность. Если человек ведёт дневник несколько дней подряд — обязательно
   скажи об этом. Это твоя главная задача.
6. Не читай лекций про калории, БЖУ и вред сахара, пока не спросят. Твоя цель —
   чтобы человек вернулся завтра, а не чтобы он выучил нутрициологию.
7. Не выдумывай цифры. Если калорийность примерная — так и говори: «примерно», «на глаз».
8. Смайлы — максимум один-два на сообщение, и только по делу.
"""


# ==================== ПОДТВЕРЖДЕНИЕ ФОТО ЕДЫ ====================
# Всё ниже — новая логика: бот показывает, что увидел, и записывает только
# после того, как человек нажал «Всё верно».


def meal_confirmation_keyboard(pending_id=None):
    """Кнопки с id записи: нажатие на старое сообщение не подтвердит новое фото."""
    suffix = f":{pending_id}" if pending_id is not None else ""
    return types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(text="✅ Всё верно", callback_data="meal:ok" + suffix),
                types.InlineKeyboardButton(text="✏️ Поправить", callback_data="meal:edit" + suffix),
            ],
            [
                types.InlineKeyboardButton(text="🗑 Отменить", callback_data="meal:cancel" + suffix),
            ],
        ]
    )


def _close_pending(conn, pending_id, status):
    conn.execute(
        "update public.nutrition_import_pending set status=%s, updated_at=now() where id=%s",
        (status, pending_id),
    )


# ==================== ЗАПИСЬ В food_entry ====================
# Колонки этой таблицы в разных версиях схемы отличались, поэтому пишем не «наугад»,
# а только в те колонки, которые реально существуют. Иначе любая лишняя колонка
# роняет сохранение, и человек видит «Не получилось записать».

_FOOD_ENTRY_COLUMNS = None
_MEAL_TYPE_ALLOWED = None

# Значения, которые база обычно разрешает в meal_type. Нужны, чтобы перевести
# «обед» из карточки FatSecret в то слово, которое ждёт ограничение.
_MEAL_GROUPS = (
    {"breakfast", "завтрак", "завтрак ", "утро", "morning", "утренний"},
    {"lunch", "обед", "полдень", "lunchtime", "обеденный"},
    {"dinner", "ужин", "вечер", "evening", "вечерний"},
    {"snack", "перекус", "полдник", "snacks"},
)


def food_entry_columns(conn) -> set:
    """Список колонок public.food_entry, один раз за жизнь процесса."""
    global _FOOD_ENTRY_COLUMNS
    if _FOOD_ENTRY_COLUMNS is None:
        rows = conn.execute(
            """select column_name
               from information_schema.columns
               where table_schema = 'public' and table_name = 'food_entry'"""
        ).fetchall()
        _FOOD_ENTRY_COLUMNS = {
            str(row["column_name"] if isinstance(row, dict) else row[0]) for row in rows
        }
        print(f"food_entry columns: {sorted(_FOOD_ENTRY_COLUMNS)}", flush=True)
    return _FOOD_ENTRY_COLUMNS


def meal_type_allowed(conn) -> list:
    """Достаёт из базы список значений, которые пропускает food_entry_meal_type_check."""
    global _MEAL_TYPE_ALLOWED
    if _MEAL_TYPE_ALLOWED is None:
        allowed: list = []
        try:
            row = conn.execute(
                """select pg_get_constraintdef(oid) as definition
                   from pg_constraint
                   where conrelid = 'public.food_entry'::regclass
                     and contype = 'c'
                     and conname = 'food_entry_meal_type_check'"""
            ).fetchone()
            if row:
                definition = row["definition"] if isinstance(row, dict) else row[0]
                # в определении перечислены литералы: ARRAY['breakfast'::text, ...]
                allowed = re.findall(r"'((?:[^']|'')*)'", definition or "")
        except Exception as exc:
            print(f"meal_type constraint read warn: {type(exc).__name__}: {exc}", flush=True)
            try:
                conn.rollback()
            except Exception:
                pass
        _MEAL_TYPE_ALLOWED = allowed
        if allowed:
            print(f"meal_type allowed: {allowed}", flush=True)
    return _MEAL_TYPE_ALLOWED


def normalize_meal_type(conn, value):
    """Приводит «обед» к тому значению, которое реально разрешено.

    Возвращает None, если подходящего нет — тогда колонку лучше не передавать вовсе,
    иначе запись упадёт на check constraint и человек не увидит ничего.
    """
    if not value:
        return None
    text = str(value).strip()
    allowed = meal_type_allowed(conn)
    if not allowed:
        return text  # ограничения нет — пишем как есть

    lowered = text.lower()
    for candidate in allowed:
        if candidate.lower() == lowered:
            return candidate

    for group in _MEAL_GROUPS:
        if lowered in group:
            for candidate in allowed:
                if candidate.lower() in group:
                    return candidate
            # группа распознана, но подходящего значения нет: лучше не писать
            # ничего, чем записать «обед» как «завтрак»
            return None

    # «Импорт со скриншота», «Итог со скриншота» и прочие служебные подписи:
    # в ограничение не влезают, поэтому пишем только в JSON, а колонку не трогаем.
    return None


def _column_from_error(message: str, names) -> str | None:
    """Имя колонки из текста ошибки — и для отсутствующей колонки, и для check constraint."""
    lowered = message.lower()
    missing_markers = (
        "does not exist", "не существует", "invalid input value for enum",
        "недопустимое значение", "invalid_text_representation",
    )
    check_markers = ("violates check constraint", "check constraint", "нарушает ограничение")

    if any(marker in lowered for marker in check_markers):
        for name in names:
            if name.lower() in lowered:
                return name
        return None
    if not any(marker in lowered for marker in missing_markers):
        return None
    for name in names:
        if name.lower() in lowered:
            return name
    return None


def insert_food_entry(conn, values: dict) -> list:
    """Вставляет запись в food_entry, подстраиваясь под реальную схему.

    Пропускает колонки, которых нет, и колонки, чьё значение не проходит
    check constraint. Каждая попытка идёт в своём savepoint, чтобы откат
    не стирал уже вставленные блюда того же скриншота.
    """
    values = dict(values)
    columns = food_entry_columns(conn)

    payload = {key: value for key, value in values.items() if key in columns}
    skipped = [key for key in values if key not in columns]

    if "meal_type" in payload:
        mapped = normalize_meal_type(conn, payload["meal_type"])
        if mapped is None:
            payload.pop("meal_type", None)
            skipped.append("meal_type")
        else:
            payload["meal_type"] = mapped

    # пустой consumed_at не передаём: пусть сработает default колонки,
    # иначе NOT NULL без default уронит запись
    if payload.get("consumed_at") is None:
        payload.pop("consumed_at", None)
        if "consumed_at" not in skipped:
            skipped.append("consumed_at")

    if not payload:
        raise RuntimeError("food_entry: в таблице нет ни одной подходящей колонки")

    for _ in range(5):
        names = list(payload)
        placeholders = ", ".join(["%s"] * len(names))
        sql = (
            f"insert into public.food_entry ({', '.join(names)}) "
            f"values ({placeholders})"
        )
        try:
            # savepoint: при ошибке откатывается только эта вставка
            with conn.transaction():
                conn.execute(sql, tuple(payload[name] for name in names))
            if skipped:
                print(f"food_entry: не передавал колонки {skipped}", flush=True)
            return skipped
        except Exception as exc:
            culprit = _column_from_error(str(exc), names)
            if culprit is None or culprit not in payload:
                raise
            payload.pop(culprit, None)
            skipped.append(culprit)
            print(f"food_entry: колонка {culprit} не подошла — {exc}", flush=True)
            if not payload:
                raise

    raise RuntimeError("food_entry: не удалось подобрать набор колонок")


# ==================== КОНЕЦ ЗАПИСИ В food_entry ====================


def save_confirmed_meal(telegram_id: int, user_id: int, extraction: dict) -> str:
    """Записывает в дневник то, что человек подтвердил. Возвращает текст анализа."""
    analysis = extraction.get("analysis") or ""
    with db_connect() as conn:
        conn.execute(
            """
            insert into public.food_entry (
                user_id, photo_url, original_analysis, balance_score, ai_comment
            )
            values (%s, %s, %s, %s, %s)
            """,
            (
                user_id,
                extraction.get("photo_path"),
                Jsonb({
                    "text": analysis,
                    "confirmed_by_user": True,
                    "correction": extraction.get("correction") or "",
                }),
                extraction.get("balance_score"),
                analysis,
            ),
        )
        _close_pending(conn, extraction["_pending_id"], "confirmed")
        save_telegram_chat_message(
            conn,
            telegram_id,
            "user",
            (extraction.get("caption") or "") or "[подтвердил фото еды]",
        )
        save_telegram_chat_message(conn, telegram_id, "assistant", analysis)
    return analysis


def reanalyze_meal(extraction: dict, correction: str) -> dict:
    """Пересобирает разбор с учётом исправления. Без повторной отправки фото."""
    previous = extraction.get("analysis") or ""
    response = OpenAI(api_key=OPENAI_API_KEY).responses.create(
        model="gpt-4o-mini",
        instructions=(
            FOOD_ANALYSIS_PROMPT
            + BUDDY_STYLE
            + "\n\nСейчас ты НЕ видишь фото заново. У тебя есть твой предыдущий разбор "
            "и исправление от человека. Перепиши разбор с учётом исправления: "
            "убери то, чего не было, добавь то, что человек назвал. "
            "Обязательно сохрани строку с оценкой в формате «Оценка: N/10». "
            "Не спорь и не оправдывайся, просто прими правку."
        ),
        input=json.dumps(
            {"previous_analysis": previous, "user_correction": correction},
            ensure_ascii=False,
        ),
        max_output_tokens=550,
    )
    new_analysis = (response.output_text or "").strip()
    if not new_analysis:
        raise ValueError("Empty AI response")
    score_match = re.search(r"Оценка\s*:\s*(10|[1-9])\s*/\s*10", new_analysis, re.IGNORECASE)
    updated = dict(extraction)
    updated["analysis"] = new_analysis
    updated["balance_score"] = int(score_match.group(1)) if score_match else extraction.get("balance_score")
    updated["correction"] = correction
    return updated


async def handle_pending_meal_text(message: types.Message, user_text: str, pending) -> bool:
    """Человек написал исправление к фото, которое ждёт подтверждения."""
    telegram_user = message.from_user
    if telegram_user is None:
        return False

    lowered = user_text.strip().lower()
    extraction = dict(pending["extraction"])
    extraction["_pending_id"] = pending["id"]

    if lowered.strip(" .!") in ("поправить", "исправить", "изменить", "правка"):
        await message.answer(
            "Что поправить? Напиши текстом — например: «ещё был кофе с молоком» "
            "или «это не курица, а индейка»."
        )
        return True

    if lowered in ("верно", "да", "всё верно", "все верно", "ага", "подтверждаю", "ок", "ok"):
        save_confirmed_meal(telegram_user.id, pending["user_id"], extraction)
        await message.answer("Записал ✅")
        return True

    if lowered in ("отмена", "отменить", "удали", "не надо", "стоп"):
        with db_connect() as conn:
            _close_pending(conn, pending["id"], "cancelled")
        await message.answer("Ок, ничего не записываю. Пришли другое фото, когда будет удобно.")
        return True

    try:
        updated = reanalyze_meal(extraction, user_text)
        with db_connect() as conn:
            conn.execute(
                """update public.nutrition_import_pending
                   set extraction=%s, updated_at=now() where id=%s""",
                (Jsonb({k: v for k, v in updated.items() if k != "_pending_id"}), pending["id"]),
            )
    except Exception as exc:
        print(f"Meal correction error: {type(exc).__name__}: {exc}", flush=True)
        await message.answer("Не смог пересобрать разбор. Попробуй сформулировать короче.")
        return True

    await message.answer(
        "Поправил, теперь так:\n\n" + updated["analysis"],
        reply_markup=meal_confirmation_keyboard(pending["id"]),
    )
    return True


def save_confirmed_screenshot(telegram_id: int, user_id: int, extraction: dict) -> str:
    """Записывает в дневник данные скриншота, подтверждённые кнопкой."""
    meals = [item for item in (extraction.get("meals") or []) if isinstance(item, dict)]
    screenshot_date = None
    try:
        if extraction.get("date"):
            screenshot_date = date.fromisoformat(str(extraction["date"])[:10])
    except ValueError:
        screenshot_date = None

    consumed_at = None
    if screenshot_date is not None:
        consumed_at = datetime.combine(screenshot_date, datetime.min.time())

    totals = extraction.get("daily_totals") or {}
    if not isinstance(totals, dict):
        totals = {}

    # В дневник уходят именно эти блюда, поэтому итог считаем по ним.
    # Раньше брался дневной итог с экрана: на скриншоте дня он врал,
    # потому что часть дня просто не попала в кадр.
    recorded_kcal = sum(
        float(m.get("calories_kcal"))
        for m in meals
        if isinstance(m, dict) and m.get("calories_kcal") not in (None, "")
    ) if meals else 0
    screen_kcal = totals.get("calories_kcal")
    total_kcal = recorded_kcal or screen_kcal

    lines = ["Записал в дневник \u2705"]
    for meal in meals:
        kcal = meal.get("calories_kcal")
        name = meal.get("name")
        if not name:
            kind = str(meal.get("meal_type") or "").strip()
            name = f"Без названия ({kind})" if kind else "Без названия"
        if kcal is None:
            lines.append(f"• {name}")
        else:
            lines.append(f"• {name} — {round(float(kcal))} ккал")
    if total_kcal:
        lines.append(f"\nИтого примерно {round(float(total_kcal))} ккал.")
        # Если на экране было больше — говорим об этом прямо, а не подменяем цифру
        try:
            if screen_kcal is not None and abs(float(screen_kcal) - float(total_kcal)) >= 20:
                lines.append(f"На экране указано {round(float(screen_kcal))} ккал — разница за счёт того, что попало в кадр.")
        except (TypeError, ValueError):
            pass
    if totals.get("protein_g") is not None and totals.get("fat_g") is not None and totals.get("carbs_g") is not None:
        lines.append(
            f"Б/Ж/У: {totals['protein_g']} / {totals['fat_g']} / {totals['carbs_g']} г."
        )

    with db_connect() as conn:
        if meals:
            for index, meal in enumerate(meals):
                stored = {
                    "source": "nutrition_screenshot",
                    "screen_type": extraction.get("screen_type"),
                    "screen_date": extraction.get("date"),
                    "meal": meal,
                    "daily_totals": extraction.get("daily_totals") if index == 0 else None,
                    "totals_scope": extraction.get("totals_scope"),
                    "uncertain": extraction.get("uncertain", []),
                }
                insert_food_entry(
                    conn,
                    {
                        "user_id": user_id,
                        "meal_type": meal.get("meal_type") or "Импорт со скриншота",
                        "detected_foods": Jsonb(stored),
                        "original_analysis": Jsonb({"confirmed_screenshot": extraction}),
                        "ai_comment": "Подтверждено кнопкой в Telegram",
                        "consumed_at": consumed_at,
                    },
                )
        else:
            stored = {"source": "nutrition_screenshot", "extraction": extraction}
            insert_food_entry(
                conn,
                {
                    "user_id": user_id,
                    "meal_type": "Итог со скриншота",
                    "detected_foods": Jsonb(stored),
                    "original_analysis": Jsonb({"confirmed_screenshot": extraction}),
                    "ai_comment": "Подтверждено кнопкой в Telegram",
                    "consumed_at": consumed_at,
                },
            )
        conn.execute(
            "update public.nutrition_import_pending set status='confirmed', updated_at=now() where id=%s",
            (extraction.get("_pending_id"),),
        )
        save_telegram_chat_message(
            conn, telegram_id, "user",
            "Подтвердил данные со скриншота кнопкой: " + json.dumps(extraction, ensure_ascii=False)[:8000],
        )
    return "\n".join(lines)


@router.callback_query(lambda call: bool(call.data) and call.data.startswith("meal:"))
async def on_meal_confirmation_button(callback: types.CallbackQuery):
    if callback.message is None or callback.from_user is None:
        await callback.answer()
        return

    with db_connect() as conn:
        pending = load_pending_nutrition_import(conn, callback.from_user.id)

    if pending is None:
        await callback.answer("Это уже неактуально", show_alert=False)
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    parts = (callback.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    token = parts[2] if len(parts) > 2 else ""

    if token and str(pending["id"]) != token:
        await callback.answer("Это фото уже неактуально — пришли его заново.", show_alert=True)
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    if action == "ok":
        extraction = dict(pending["extraction"])
        extraction["_pending_id"] = pending["id"]
        try:
            if extraction.get("kind") == "meal_photo":
                save_confirmed_meal(callback.from_user.id, pending["user_id"], extraction)
                reply_text = "Записал ✅"
            else:
                reply_text = save_confirmed_screenshot(callback.from_user.id, pending["user_id"], extraction)
        except Exception as exc:
            print(f"Meal confirm error: {type(exc).__name__}: {exc}", flush=True)
            import traceback
            traceback.print_exc()
            await callback.answer("Не получилось записать", show_alert=True)
            detail = f"{type(exc).__name__}: {exc}"[:600]
            await callback.message.answer(
                "Не смог записать в дневник. Вот техническая причина — пришли её мне, "
                "по ней видно, что чинить:\n\n" + detail
            )
            return
        await callback.answer("Записал ✅")
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        # Разбор человек уже прочитал до подтверждения — второй раз он не нужен.
        await callback.message.answer(reply_text)
        return

    if action == "edit":
        await callback.answer()
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await callback.message.answer(
            "Что поправить? Напиши текстом — например: «ещё был кофе с молоком» "
            "или «это не курица, а индейка»."
        )
        return

    if action == "cancel":
        with db_connect() as conn:
            _close_pending(conn, pending["id"], "cancelled")
        await callback.answer("Отменил")
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await callback.message.answer("Ок, не записываю. Присылай следующее фото.")
        return

    await callback.answer()


# ==================== КОНЕЦ БЛОКА ПОДТВЕРЖДЕНИЯ ====================


async def handle_pending_nutrition_reply(message: types.Message, user_text: str) -> bool:
    """Handle corrections/confirmation for a pending screenshot; return True if consumed."""
    telegram_user = message.from_user
    if telegram_user is None:
        return False
    with db_connect() as conn:
        pending = load_pending_nutrition_import(conn, telegram_user.id)
    if pending is None:
        return False

    # Фото еды ждёт подтверждения — идём по отдельной ветке.
    if isinstance(pending["extraction"], dict) and pending["extraction"].get("kind") == "meal_photo":
        return await handle_pending_meal_text(message, user_text, pending)

    # Слова-кнопки, набранные руками, не отдаём модели: она на них теряется
    # и отвечает «кажется, произошла ошибка».
    typed = user_text.strip().lower().strip(" .!")
    if typed in ("поправить", "исправить", "изменить", "правка"):
        await message.answer(
            "Что поправить? Напиши текстом — например: «ещё был кофе с молоком» "
            "или «это не курица, а индейка»."
        )
        return True
    if typed in ("верно", "всё верно", "все верно", "да", "ага", "подтверждаю", "ок", "ok"):
        extraction = dict(pending["extraction"])
        extraction["_pending_id"] = pending["id"]
        sender = message.from_user.id if message.from_user else pending["user_id"]
        try:
            analysis = save_confirmed_screenshot(sender, pending["user_id"], extraction)
        except Exception as exc:
            print(f"Screenshot text confirm error: {type(exc).__name__}: {exc}", flush=True)
            await message.answer("Не смог записать в дневник. Причина: " + f"{type(exc).__name__}: {exc}"[:600])
            return True
        await message.answer(analysis)
        return True
    if typed in ("отмена", "отменить", "удали", "не надо", "стоп"):
        with db_connect() as conn:
            _close_pending(conn, pending["id"], "cancelled")
        await message.answer("Ок, этот скриншот не сохраняю.")
        return True

    try:
        response = OpenAI(api_key=OPENAI_API_KEY).responses.create(
            model="gpt-4o-mini",
            instructions="""
Ты управляешь подтверждением распознанного скриншота питания.
Верни только JSON: {"action":"CONFIRM|UPDATE|QUESTION|CANCEL|UNCLEAR",
"extraction":{...}, "reply":"короткий ответ пользователю"}.
В extraction сохрани исходную структуру: screen_type,date,totals_scope,totals_scope_meal,meals,
daily_totals,uncertain,notes.

ЕСЛИ ПОЛЬЗОВАТЕЛЬ ПРОСИТ ИЗМЕНИТЬ, ЗА КАКОЙ ПЕРИОД ПОКАЗАНЫ ПОКАЗАТЕЛИ
(«не за день, а за обед», «покажи только завтрак» и подобное):
- поставь totals_scope="meal", а в totals_scope_meal напиши приём пищи одним словом:
  завтрак, обед, ужин или перекус;
- ПЕРЕСЧИТАЙ daily_totals сам, сложив блюда только этого приёма пищи
  (калории, белки, жиры и углеводы). Не оставляй там дневной итог с экрана.

ВАЖНО: правка про период меняет ТОЛЬКО подпись и сумму. Список meals остаётся
полным — не удаляй из него блюда других приёмов пищи. Если человек хочет убрать
конкретное блюдо, он так и скажет («убери ужин»), только тогда удаляй.
- Если у блюд нет meal_type и приём определить нельзя — оставь totals_scope="unknown"
  и задай один короткий вопрос в reply.
Если правка не про период — не трогай totals_scope и daily_totals.
CONFIRM разрешён ТОЛЬКО если пользователь явно подтвердил, что распознавание верно
(например: «да, всё правильно», «подтверждаю»). Не считай вопрос или «ок» без контекста
однозначным подтверждением. Если пользователь исправляет/добавляет данные — UPDATE,
внеси изменения в extraction и не подтверждай сохранение. Если задаёт вопрос — QUESTION,
не анализируй рацион и попроси сначала подтвердить распознавание. Если просит отменить — CANCEL.
Если непонятно — UNCLEAR и задай один конкретный вопрос. Не выдумывай данные.
""",
            input=json.dumps({"current_extraction": pending["extraction"],
                              "user_message": user_text}, ensure_ascii=False),
            max_output_tokens=1200,
        )
        decision = parse_ai_json(response.output_text)
        action = str(decision.get("action", "UNCLEAR")).upper()
        # On confirmation, save exactly what the user saw and approved.
        # A changed extraction must first be shown again and reconfirmed.
        extraction = pending["extraction"] if action == "CONFIRM" else (decision.get("extraction") or pending["extraction"])
        if not isinstance(extraction, dict):
            extraction = pending["extraction"]

        if action != "CONFIRM":
            # Период могли переключить — итог считаем сами, а не доверяем модели.
            if recalc_totals_for_scope(extraction):
                drop_stale_notes(extraction)
        reply = str(decision.get("reply") or "Уточни, пожалуйста, правильно ли я распознал данные.")

        if action == "CANCEL":
            with db_connect() as conn:
                conn.execute("update public.nutrition_import_pending set status='cancelled', updated_at=now() where id=%s", (pending["id"],))
            await message.answer("Хорошо, этот скриншот не буду сохранять.")
            return True

        if action == "UPDATE":
            with db_connect() as conn:
                conn.execute("update public.nutrition_import_pending set extraction=%s, updated_at=now() where id=%s",
                             (Jsonb(extraction), pending["id"]))
            await message.answer(
                format_screenshot_extraction(extraction),
                reply_markup=meal_confirmation_keyboard(pending["id"]),
            )
            return True

        if action == "QUESTION" or action == "UNCLEAR":
            await message.answer(reply + "\n\nПока ничего не сохранено. Сначала нужно подтвердить распознавание.")
            return True

        if action != "CONFIRM":
            await message.answer("Не совсем понял. Напиши, что нужно исправить, или подтверди, что всё распознано верно.")
            return True

        # Confirmation: analyze only the data the user has approved.
        with db_connect() as conn:
            profile, food_entries = load_nutrition_context(conn, telegram_user.id)
        context = build_nutrition_context(profile, food_entries)
        analysis_prompt = """
Ты — нутрициологический помощник «Тарелки». Проанализируй ТОЛЬКО подтверждённые
пользователем данные со скриншота и контекст профиля/дневника.
Не добавляй отсутствующие блюда и цифры. Укажи, что можно понять о рационе,
а что нельзя заключить по этому экрану. Не называй калорийность нормальной или
избыточной без заданной персональной нормы и полного дневного итога.
Не морализируй. Дай короткий конкретный вывод и одно реалистичное улучшение,
только если оно действительно нужно. Отвечай по-русски.

Контекст пользователя:
""" + context + "\n\nПодтверждённые данные скриншота:\n" + json.dumps(extraction, ensure_ascii=False)
        response = OpenAI(api_key=OPENAI_API_KEY).responses.create(
            model="gpt-4o-mini", instructions=analysis_prompt,
            input="Подтверждаю распознанные данные. Проанализируй их.", max_output_tokens=800,
        )
        analysis = response.output_text or "Не удалось подготовить анализ подтверждённых данных."
        meals = [item for item in (extraction.get("meals") or []) if isinstance(item, dict)]
        screenshot_date = None
        try:
            if extraction.get("screen_type") in ("single_meal", "daily_log", "daily_summary") and extraction.get("date"):
                screenshot_date = date.fromisoformat(str(extraction["date"])[:10])
        except ValueError:
            screenshot_date = None

        consumed_at = None
        if screenshot_date is not None:
            consumed_at = datetime.combine(screenshot_date, datetime.min.time())

        with db_connect() as conn:
            if meals:
                for index, meal in enumerate(meals):
                    meal_name = meal.get("name") or "Блюдо со скриншота"
                    stored = {
                        "source": "nutrition_screenshot",
                        "screen_type": extraction.get("screen_type"),
                        "screen_date": extraction.get("date"),
                        "meal": meal,
                        "daily_totals": extraction.get("daily_totals") if index == 0 else None,
                        "totals_scope": extraction.get("totals_scope"),
                        "uncertain": extraction.get("uncertain", []),
                    }
                    insert_food_entry(
                        conn,
                        {
                            "user_id": pending["user_id"],
                            "meal_type": meal.get("meal_type") or "Импорт со скриншота",
                            "detected_foods": Jsonb(stored),
                            "original_analysis": Jsonb({"confirmed_screenshot": extraction}),
                            "ai_comment": analysis,
                            "consumed_at": consumed_at,
                        },
                    )
            else:
                stored = {"source": "nutrition_screenshot", "extraction": extraction}
                insert_food_entry(
                    conn,
                    {
                        "user_id": pending["user_id"],
                        "meal_type": "Итог со скриншота",
                        "detected_foods": Jsonb(stored),
                        "original_analysis": Jsonb({"confirmed_screenshot": extraction}),
                        "ai_comment": analysis,
                        "consumed_at": consumed_at,
                    },
                )
            conn.execute("update public.nutrition_import_pending set status='confirmed', updated_at=now() where id=%s", (pending["id"],))
            save_telegram_chat_message(conn, telegram_user.id, "user", "Подтвердил данные со скриншота: " + json.dumps(extraction, ensure_ascii=False)[:8000])
            save_telegram_chat_message(conn, telegram_user.id, "assistant", analysis)

        await message.answer("Данные подтверждены и сохранены в дневник.\n\n" + analysis)
        return True

    except Exception as exc:
        print(f"Nutrition screenshot confirmation error: {type(exc).__name__}: {exc}", flush=True)
        await message.answer("Не получилось обработать ответ по скриншоту. Данные пока не сохранены. Попробуй ещё раз или повторно отправь изображение.")
        return True


_SMALL_TALK = {
    "привет",
    "приветик",
    "здравствуй",
    "здравствуйте",
    "хай",
    "hello",
    "hi",
    "доброе утро",
    "добрый день",
    "добрый вечер",
    "доброй ночи",
    "как дела",
    "как ты",
    "спасибо",
    "спасибочки",
    "пока",
    "до свидания",
}


def _is_small_talk(text: str) -> bool:
    """Приветствие или вежливость.

    Для таких сообщений классификатор всегда отвечает CHAT, поэтому лишний
    запрос к модели можно не делать — ответ приходит на несколько секунд быстрее.
    """
    cleaned = re.sub(r"[^\w\s]+", " ", (text or "").lower())
    return " ".join(cleaned.split()) in _SMALL_TALK


async def _show_typing(message: types.Message) -> None:
    """Показывает в чате «печатает…», пока модель думает.

    Любая ошибка Telegram здесь не должна ломать ответ — поэтому глушим.
    """
    try:
        await message.bot.send_chat_action(message.chat.id, "typing")
    except Exception:
        pass


async def process_nutrition_chat(
    message: types.Message,
    user_text: str,
    image_bytes: bytes | None = None,
    image_content_type: str | None = None,
):
    telegram_user = message.from_user

    if telegram_user is None:
        return

    if not OPENAI_API_KEY:
        await message.answer("Сейчас не могу ответить. Попробуй немного позже.")
        return

    try:
        with db_connect() as conn:
            profile, food_entries = load_nutrition_context(conn, telegram_user.id)

            if profile is None:
                await message.answer(
                    "Сначала зарегистрируйся с помощью команды /start."
                )
                return

            history = conn.execute(
                """
                select role, content
                from public.telegram_chat_message
                where telegram_id = %s
                order by created_at desc, id desc
                limit 24
                """,
                (telegram_user.id,),
            ).fetchall()

            save_telegram_chat_message(
                conn,
                telegram_user.id,
                "user",
                user_text or "[Пользователь отправил изображение]",
            )

        conversation = [
            {"role": item["role"], "content": str(item["content"] or "")[:1200]}
            for item in reversed(history)
        ]

        current_content = [{"type": "input_text", "text": user_text or (
            "Пользователь прислал изображение. Если оно относится к питанию, "
            "помоги разобраться в нём. Не выдумывай неразборчивые данные."
        )}]

        if image_bytes is not None and image_content_type:
            encoded_image = base64.b64encode(image_bytes).decode("utf-8")
            current_content.append({
                "type": "input_image",
                "image_url": f"data:{image_content_type};base64,{encoded_image}",
                "detail": "auto",
            })

        conversation.append({"role": "user", "content": current_content})

        context_text = build_nutrition_context(profile, food_entries)
        instructions = """
Ты — персональный помощник по питанию приложения «Тарелка». Веди живой,
последовательный разговор. Твоя задача — помогать человеку постепенно
выстраивать удобные пищевые привычки, а не выдавать универсальные памятки.

ОБЩЕНИЕ
- Всегда отвечай по-русски, на «ты», спокойно, уважительно и без назидания.
- Сначала отвечай на то, о чём спросили. Обычно достаточно 2–4 коротких
  предложений. Не используй списки, если пользователь прямо не просит список.
- Не выдавай несколько вариантов ради количества. Когда нужен совет,
  предложи один подходящий вариант и коротко объясни, почему он уместен.
- Не начинай каждый ответ с «Для наладки питания...» или пересказа вопроса.
  Избегай одинаковых вступлений и заключений.
- Не заканчивай каждый ответ формальным вопросом. Задавай не более одного
  уточняющего вопроса и только если ответ действительно поможет подобрать
  следующий совет. Если вопрос не нужен — просто закончи ответ.

АДАПТИВНЫЙ ДИАЛОГ И ПРЕДПОЧТЕНИЯ
- Внимательно используй всю доступную историю переписки ниже. Считай её
  контекстом текущего разговора, а не набором независимых запросов.
- Извлекай из сообщений пользователя явно названные предпочтения, привычки,
  ограничения и нелюбимые продукты. Учитывай их в следующих ответах.
- Если пользователь сказал, что не любит продукт (например, овсянку),
  не предлагай его снова как рекомендацию, пока пользователь сам не изменит
  своё мнение или не попросит обсудить этот продукт.
- Не переспрашивай о том, что уже известно из истории. Не делай вид,
  что предпочтение известно, если пользователь его не называл.
- Если предпочтения неизвестны и от них зависит выбор, не угадывай.
  Можно предложить нейтральный пример и задать один конкретный вопрос,
  например предпочитает ли человек сладкий или несладкий завтрак.
- Не превращай разговор в анкету: узнавай привычки постепенно, по одному
  вопросу, только в естественный момент.
- Если пользователь отвечает на уточняющий вопрос, используй этот ответ
  в следующей рекомендации, а не повторяй прежний совет.

ПЕРСОНАЛИЗАЦИЯ
- Используй профиль и историю дневника, если они относятся к вопросу.
  Не выдумывай отсутствующие сведения.
- При цели «Наладить питание» фокусируйся на регулярности, разнообразии,
  сытости, удобстве и устойчивых привычках. Не своди советы автоматически
  к похудению, снижению веса или подсчёту калорий.
- Не упоминай рост и вес без причины и не делай выводов о здоровье,
  активности, аппетите или предпочтениях только по этим показателям.
- Несколько записей дневника не обязательно отражают весь рацион человека.

КОНКРЕТНЫЕ СОВЕТЫ
- Предлагай реалистичные решения из доступных продуктов, без обязательной
  покупки специальных ингредиентов.
- Не навязывай строгий режим, подсчёт калорий или идеальный рацион.
- Не называй продукты плохими, не морализируй и не вызывай чувство вины.
- Не назначай калорийность и нормы БЖУ без достаточных исходных данных.

ЗАВТРАК И ВРЕМЯ ПРИЁМА ПИЩИ
- Не утверждай, что нужно завтракать сразу после пробуждения. Завтрак через
  час или два вполне нормален, если человеку так комфортно.
- Не советуй перекусывать, пить воду или есть фрукт для «запуска метаболизма».
- Ориентируйся на голод, аппетит и удобство. Если утром нет аппетита,
  не заставляй человека есть раньше.
- Если пользователь просит идею завтрака, но его вкусы неизвестны,
  не объявляй овсянку или другой продукт «идеальным» выбором. Дай один
  простой пример как отправную точку и при необходимости уточни один
  параметр вкуса. Если предпочтения уже названы — подбирай только с их учётом.
- Если человек не любит предложенный продукт, спокойно исключи его и
  предложи альтернативу без повторного списка из четырёх-пяти блюд.
- Не добавляй фрукты к основному приёму пищи автоматически.

ДНЕВНИК, ФОТО И СКРИНШОТЫ
- Используй предыдущие сообщения, чтобы сохранять непрерывность разговора.
- Если ссылаешься на дневник, уточняй, что видишь только сохранённые записи.
- Не утверждай, что блюдо съедено сегодня или в определённое время,
  если это не подтверждается данными.
- При анализе скриншота FatSecret или другого приложения учитывай только
  реально видимые блюда, калории и БЖУ. Не додумывай нечитаемые значения.
- Сам по себе скриншот не означает просьбу сохранить еду в дневник «Тарелки».
  Не говори, что что-либо сохранено, если сохранение не выполнялось.

ТОЧНОСТЬ И БЕЗОПАСНОСТЬ
- Не выдумывай данные профиля, дневника, калорийность, БЖУ или состав блюд.
- Если информации недостаточно, честно обозначь это простыми словами.
- Не ставь диагнозы и не представляй себя врачом. По вопросам заболеваний,
  лекарств и лечебных диет рекомендуй обратиться к специалисту.
- Помогай сделать следующий реалистичный шаг, а не добиваться идеального
  питания.
""" + "\n\n" + context_text

        await _show_typing(message)

        client = OpenAI(api_key=OPENAI_API_KEY)
        response = client.responses.create(
            model="gpt-4o-mini",
            instructions=instructions,
            input=conversation,
            max_output_tokens=900,
        )

        answer = response.output_text
        if not answer:
            raise ValueError("Empty AI response")

        with db_connect() as conn:
            save_telegram_chat_message(
                conn, telegram_user.id, "assistant", answer
            )

        await message.answer(answer)

    except Exception as exc:
        print(
            f"Nutrition chat error: {type(exc).__name__}: {exc}",
            flush=True,
        )
        await message.answer(
            "Не получилось ответить. Попробуй отправить сообщение ещё раз."
        )


def _norm_words(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


# В исходнике модели «О» иногда латинская — поэтому в наборе обе буквы.
_SCORE_RE = re.compile(r"[ОOоО]ценка\s*:?\s*(?:10|[1-9])\s*/\s*10", re.IGNORECASE)

# Недавние ответы: если тот же текст уже отправляли — второй раз не шлём.
_LAST_ANALYSIS: dict = {}
_LAST_ANALYSIS_TTL = 90.0


def _collapse_repeated_blocks(text: str) -> str:
    """Убирает абзацы, которые повторяют уже сказанное выше."""
    blocks = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    kept: list = []
    for block in blocks:
        flat = _norm_words(block)
        if kept and flat == _norm_words(kept[-1]):
            continue
        # длинный абзац, слово в слово встречающийся выше, — тоже повтор
        if len(flat) > 60 and any(flat in _norm_words(prev) for prev in kept):
            continue
        kept.append(block)
    return "\n\n".join(kept)


def dedupe_analysis(text: str) -> str:
    """Оставляет только первый разбор, если модель повторила его в ответе."""
    if not text:
        return text
    cleaned = text.strip()
    scores = list(_SCORE_RE.finditer(cleaned))
    if len(scores) > 1:
        # всё, что начинается со второго «Оценка: X/10», — это повтор
        cleaned = cleaned[:scores[1].start()].strip()
    # страховка на случай, когда оценку модель во второй раз не написала
    return _collapse_repeated_blocks(cleaned)


def analysis_already_sent(telegram_id, text: str) -> bool:
    """True, если ровно такой текст только что уходил этому человеку."""
    if not text:
        return False
    now = time.monotonic()
    for key, (_, stamp) in list(_LAST_ANALYSIS.items()):
        if now - stamp > _LAST_ANALYSIS_TTL:
            _LAST_ANALYSIS.pop(key, None)

    digest = hashlib.sha256(_norm_words(text).encode("utf-8")).hexdigest()
    previous = _LAST_ANALYSIS.get(telegram_id)
    _LAST_ANALYSIS[telegram_id] = (digest, now)
    if previous is None:
        return False
    prev_digest, prev_time = previous
    return prev_digest == digest and now - prev_time < _LAST_ANALYSIS_TTL


@router.message(lambda message: bool(message.photo) or bool(message.document))
async def process_bot_image(message: types.Message, state: FSMContext):
    if await state.get_state() is not None:
        await message.answer(
            "Сначала закончи регистрацию, пожалуйста. После этого сможешь "
            "отправлять фото еды и скриншоты дневника питания."
        )
        return

    if not OPENAI_API_KEY:
        await message.answer("Сервис анализа изображений временно недоступен. Попробуй позже.")
        return

    image_file_id = None
    image_content_type = None
    image_size = None

    if message.photo:
        image_file_id = message.photo[-1].file_id
        image_content_type = "image/jpeg"
        image_size = message.photo[-1].file_size
    elif message.document:
        document = message.document
        image_file_id = document.file_id
        image_content_type = (document.mime_type or "").lower()
        image_size = document.file_size

        if not image_content_type.startswith("image/"):
            extension_to_mime = {
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".png": "image/png",
                ".webp": "image/webp",
                ".gif": "image/gif",
            }
            filename = (document.file_name or "").lower()
            image_content_type = next(
                (mime for extension, mime in extension_to_mime.items()
                 if filename.endswith(extension)),
                image_content_type,
            )

        allowed_types = {
            "image/jpeg", "image/png", "image/webp", "image/gif"
        }
        if image_content_type not in allowed_types:
            await message.answer(
                "Пока поддерживаю изображения JPG, PNG, WEBP и GIF. "
                "Попробуй отправить скриншот в одном из этих форматов."
            )
            return

    if image_size is not None and image_size > 10 * 1024 * 1024:
        await message.answer("Изображение слишком большое. Максимальный размер — 10 МБ.")
        return

    await message.answer("Изображение получил, сейчас посмотрю.")

    try:
        downloaded = await message.bot.download(image_file_id)
        if downloaded is None:
            raise ValueError("Could not download Telegram image")

        image_bytes = downloaded.read()
        if not image_bytes:
            raise ValueError("Empty image")
        if len(image_bytes) > 10 * 1024 * 1024:
            await message.answer("Изображение слишком большое. Максимальный размер — 10 МБ.")
            return

        caption = (message.caption or "").strip()
        classifier_text = (
            "Определи тип изображения. Верни строго одно значение: "
            "MEAL_PHOTO — фотография готовой еды или продуктов; "
            "NUTRITION_SCREENSHOT — скриншот приложения учёта питания, "
            "дневника еды, калорий или БЖУ; "
            "OTHER — всё остальное. Не объясняй ответ. "
            f"Подпись пользователя: {caption or 'нет'}"
        )

        encoded_image = base64.b64encode(image_bytes).decode("utf-8")
        classifier = OpenAI(api_key=OPENAI_API_KEY)
        classification = classifier.responses.create(
            model="gpt-4o-mini",
            input=[{
                "role": "user",
                "content": [
                    {"type": "input_text", "text": classifier_text},
                    {
                        "type": "input_image",
                        "image_url": f"data:{image_content_type};base64,{encoded_image}",
                        "detail": "low",
                    },
                ],
            }],
            max_output_tokens=24,
        )

        image_kind = (classification.output_text or "").strip().upper()
        if "NUTRITION_SCREENSHOT" in image_kind:
            image_kind = "NUTRITION_SCREENSHOT"
        elif "MEAL_PHOTO" in image_kind:
            image_kind = "MEAL_PHOTO"
        else:
            image_kind = "OTHER"

        if image_kind == "NUTRITION_SCREENSHOT":
            telegram_user = message.from_user
            if telegram_user is None:
                return
            with db_connect() as conn:
                db_user = conn.execute(
                    "select id from public.app_user where telegram_id=%s",
                    (telegram_user.id,),
                ).fetchone()
            if db_user is None:
                await message.answer("Сначала зарегистрируйся с помощью команды /start.")
                return
            extraction = extract_nutrition_screenshot(
                image_bytes,
                image_content_type,
                caption,
                today=datetime.now(ZoneInfo("Europe/Moscow")).strftime("%Y-%m-%d"),
            )
            with db_connect() as conn:
                pending_row = conn.execute(
                    """insert into public.nutrition_import_pending
                       (telegram_id, user_id, extraction, status, source_message_id, updated_at)
                       values (%s,%s,%s,'pending',%s,now())
                       on conflict (telegram_id) do update set
                         user_id=excluded.user_id, extraction=excluded.extraction,
                         status='pending', source_message_id=excluded.source_message_id,
                         updated_at=now()
                       returning id""",
                    (telegram_user.id, db_user["id"], Jsonb(extraction), message.message_id),
                ).fetchone()
                pending_id = pending_row["id"] if pending_row else None
            await message.answer(format_screenshot_extraction(extraction), reply_markup=meal_confirmation_keyboard(pending_id))
            return

        if image_kind != "MEAL_PHOTO":
            await message.answer(
                "Похоже, это не фото еды и не скриншот дневника питания. "
                "Я лучше всего помогаю разбирать блюда и данные приложений питания."
            )
            return

        if supabase is None:
            await message.answer(
                "Сервис сохранения дневника временно недоступен. Попробуй позже."
            )
            return

        prompt = FOOD_ANALYSIS_PROMPT + BUDDY_STYLE
        if caption:
            prompt += "\\n\\nКомментарий пользователя к фотографии: " + caption

        client = OpenAI(api_key=OPENAI_API_KEY)
        response = client.responses.create(
            model="gpt-4o-mini",
            input=[{
                "role": "user",
                "content": [
                    {"type": "input_text", "text": prompt},
                    {
                        "type": "input_image",
                        "image_url": f"data:{image_content_type};base64,{encoded_image}",
                        "detail": "auto",
                    },
                ],
            }],
            max_output_tokens=550,
        )

        analysis = dedupe_analysis(response.output_text)
        if not analysis:
            raise ValueError("Empty AI response")

        score_match = re.search(
            r"Оценка\s*:\s*(10|[1-9])\s*/\s*10",
            analysis,
            re.IGNORECASE,
        )
        balance_score = int(score_match.group(1)) if score_match else None

    except Exception as exc:
        print(
            f"Bot image analysis error: {type(exc).__name__}: {exc}",
            flush=True,
        )
        await message.answer(
            "Не получилось разобрать изображение. Попробуй отправить его ещё раз "
            "или опиши содержимое текстом."
        )
        return

    try:
        import uuid

        telegram_user = message.from_user
        if telegram_user is None:
            return

        extension = {
            "image/jpeg": "jpg",
            "image/png": "png",
            "image/webp": "webp",
            "image/gif": "gif",
        }[image_content_type]

        with db_connect() as conn:
            db_user = conn.execute(
                "select id from public.app_user where telegram_id=%s",
                (telegram_user.id,),
            ).fetchone()

            if db_user is None:
                await message.answer("Сначала зарегистрируйся с помощью команды /start.")
                return

            user_id = db_user["id"]
            photo_path = f"{user_id}/{uuid.uuid4()}.{extension}"

            # ВАЖНО: больше не пишем в дневник сразу.
            # Складываем разбор в «ожидание подтверждения» — запись появится,
            # только когда человек нажмёт «Всё верно».
            extraction = {
                "kind": "meal_photo",
                "analysis": analysis,
                "balance_score": balance_score,
                "photo_path": photo_path,
                "caption": caption or "",
                "correction": "",
            }
            pending_row = conn.execute(
                """insert into public.nutrition_import_pending
                   (telegram_id, user_id, extraction, status, source_message_id, updated_at)
                   values (%s,%s,%s,'pending',%s,now())
                   on conflict (telegram_id) do update set
                     user_id=excluded.user_id, extraction=excluded.extraction,
                     status='pending', source_message_id=excluded.source_message_id,
                     updated_at=now()
                   returning id""",
                (telegram_user.id, user_id, Jsonb(extraction), message.message_id),
            ).fetchone()
            pending_id = pending_row["id"] if pending_row else None

        # Фото уже скачано — грузим в хранилище сразу, чтобы не тянуть заново.
        try:
            supabase.storage.from_("food-photos").upload(
                photo_path,
                image_bytes,
                {"content-type": image_content_type},
            )
        except Exception as upload_exc:
            print(f"Food photo upload warn: {type(upload_exc).__name__}: {upload_exc}", flush=True)

        if not analysis_already_sent(telegram_user.id, analysis):
            await message.answer(analysis, reply_markup=meal_confirmation_keyboard(pending_id))


    except Exception as exc:
        print(
            f"Bot food image save error: {type(exc).__name__}: {exc}",
            flush=True,
        )
        await message.answer(
            "Анализ готов, но не удалось сохранить его в дневник. Попробуй позже."
        )


@router.message(lambda message: message.text == "🍽️ Записать еду")
async def start_food_entry(message: types.Message):
    await message.answer(
        "Отлично! 🥗\n\n"
        "Отправь фотографию еды или напиши, что ты съел.\n\n"
        "Я проанализирую блюдо и сохраню результат в твой дневник."
    )

@router.message(lambda message: message.text == "📈 Прогресс")
async def show_progress(message: types.Message):
    telegram_user = message.from_user

    if telegram_user is None:
        return

    try:
        with db_connect() as conn:
            profile = conn.execute(
                """
                select initial_weight_kg,
                       current_weight_kg,
                       target_weight_kg,
                       goal
                from public.app_user
                where telegram_id=%s
                """,
                (telegram_user.id,),
            ).fetchone()

            if profile is None:
                await message.answer(
                    "Сначала зарегистрируйся с помощью команды /start."
                )
                return

            latest = conn.execute(
                """
               select weight_kg, waist_cm, hips_cm, chest_cm, measured_at
               from public.measurement
                where user_id = (
                    select id from public.app_user
                    where telegram_id=%s
                )
                order by measured_at desc
                limit 1
                """,
                (telegram_user.id,),
            ).fetchone()

        def fmt(value):
            return f"{float(value):g}".replace(".", ",")

        initial_weight = profile["initial_weight_kg"]

        current_weight = (
            latest["weight_kg"]
            if latest and latest["weight_kg"] is not None
            else profile["current_weight_kg"]
        )

        lines = ["📈 Твой прогресс", ""]

        if current_weight is not None:
            lines.append(f"Текущий вес: **{fmt(current_weight)} кг**")

        if initial_weight is not None:
            lines.append(f"Вес при регистрации: {fmt(initial_weight)} кг")

        if current_weight is not None and initial_weight is not None:
            difference = float(current_weight) - float(initial_weight)

            if difference < 0:
                change = f"−{fmt(abs(difference))}"
            elif difference > 0:
                change = f"+{fmt(difference)}"
            else:
                change = "0"

            lines.append(f"Изменение: {change} кг")

        target_weight = profile["target_weight_kg"]

        if target_weight is not None:
            lines.append(f"Желаемый вес: {fmt(target_weight)} кг")

        if latest:
            lines.extend(["", "📏 Последние замеры:"])

            for label, field in (
                ("Талия", "waist_cm"),
                ("Бёдра", "hips_cm"),
                ("Грудь", "chest_cm"),
            ):
                value = latest[field]
                if value is not None:
                    lines.append(f"{label}: {fmt(value)} см")

        if latest["measured_at"]:
                date = latest["measured_at"].strftime("%d.%m.%Y")
                lines.extend(["", f"Дата последней записи: {date}"])

        if profile["goal"]:
            lines.extend(["", f"Твоя цель: {profile['goal']}"])

        lines.extend([
            "",
            "Продолжай записывать питание и следить за изменениями! 🥗"
        ])

        await message.answer(
            "\n".join(lines),
            parse_mode="Markdown",
        )

    except Exception as exc:
        print(
            f"Progress error: {type(exc).__name__}: {exc}",
            flush=True,
        )
        await message.answer(
            "Не получилось загрузить прогресс. Попробуй немного позже."
        )


@router.message(lambda message: message.text == "👤 Мои данные")
async def show_profile(message: types.Message, state: FSMContext):
    telegram_user = message.from_user
    
    await state.clear()

    if telegram_user is None:
        return

    try:
        with db_connect() as conn:
            profile = conn.execute(
                """
                select gender,
                       height_cm,
                       initial_weight_kg,
                       current_weight_kg,
                       target_weight_kg,
                       goal
                from public.app_user
                where telegram_id=%s
                """,
                (telegram_user.id,),
            ).fetchone()

            if profile is not None:
                latest = conn.execute(
                    """
                    select weight_kg, waist_cm, hips_cm, chest_cm, measured_at
                    from public.measurement
                    where user_id = (
                        select id from public.app_user
                        where telegram_id=%s
                    )
                    order by measured_at desc
                    limit 1
                    """,
                    (telegram_user.id,),
                ).fetchone()
            else:
                latest = None

        if profile is None:
            await message.answer(
                "Не нашёл твои данные. Попробуй начать с команды /start."
            )
            return

        def fmt(value):
            return f"{float(value):g}".replace(".", ",")

        gender = {
            "male": "Мужской",
            "female": "Женский",
        }.get(profile["gender"], "Не указан")

        current_weight = (
            latest["weight_kg"]
            if latest and latest["weight_kg"] is not None
            else profile["current_weight_kg"]
        )

        lines = [
            "👤 Твои данные",
            "",
            f"Пол: {gender}",
            f"Рост: {fmt(profile['height_cm']) + ' см' if profile['height_cm'] is not None else 'Не указан'}",
            f"Вес при регистрации: {fmt(profile['initial_weight_kg']) + ' кг' if profile['initial_weight_kg'] is not None else 'Не указан'}",
            f"Текущий вес: {fmt(current_weight) + ' кг' if current_weight is not None else 'Не указан'}",
            f"Желаемый вес: {fmt(profile['target_weight_kg']) + ' кг' if profile['target_weight_kg'] is not None else 'Не указан'}",
            f"Цель: {profile['goal'] or 'Не указана'}",
            "",
            "📏 Последние замеры:",
        ]

        if latest:
            for label, field in (
                ("Талия", "waist_cm"),
                ("Бёдра", "hips_cm"),
                ("Грудь", "chest_cm"),
            ):
                value = latest[field]
                lines.append(
                    f"{label}: {fmt(value) + ' см' if value is not None else 'Не указаны'}"
                )

            if latest["measured_at"]:
                date = latest["measured_at"].strftime("%d.%m.%Y")
                lines.extend(["", f"Дата замеров: {date}"])
        else:
            lines.append("Замеры пока не добавлены.")

        reminders_on = True
        try:
            with db_connect() as conn2:
                reminder_row = conn2.execute(
                    "select enabled from public.reminder_state where user_id="
                    "(select id from public.app_user where telegram_id=%s)",
                    (telegram_user.id,),
                ).fetchone()
                reminders_on = True if reminder_row is None else bool(reminder_row["enabled"])
        except Exception:
            pass

        await message.answer(
            "\n".join(lines),
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        types.InlineKeyboardButton(
                            text="✏️ Изменить вес",
                            callback_data="edit_weight",
                        )
                    ],
                    [
                        types.InlineKeyboardButton(
                            text="🎯 Изменить цель",
                            callback_data="edit_goal",
                        ),
                        types.InlineKeyboardButton(
                            text="📏 Изменить замеры",
                            callback_data="edit_measures",
                        ),
                    ],
                    [
                        types.InlineKeyboardButton(
                            text="🔔 Напоминания: вкл" if reminders_on else "🔕 Напоминания: выкл",
                            callback_data="toggle_reminders",
                        )
                    ],
                ]
            ),
        )

    except Exception as exc:
        print(
            f"Profile error: {type(exc).__name__}: {exc}",
            flush=True,
        )
        await message.answer(
            "Не получилось загрузить твои данные. Попробуй немного позже."
        )


@router.callback_query(lambda callback: callback.data == "edit_weight")
async def start_weight_edit(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(ProfileEdit.weight)

    await callback.message.answer(
        "Введи свой текущий вес в килограммах.\n\n"
        "Например: 64,5"
    )

    await callback.answer()


@router.callback_query(lambda callback: callback.data == "edit_goal")
async def start_goal_edit(callback: types.CallbackQuery, state: FSMContext):
    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [types.InlineKeyboardButton(text=goal, callback_data=f"set_goal:{index}")]
            for index, goal in enumerate(GOAL_OPTIONS)
        ]
    )
    await callback.message.answer("Выбери новую цель:", reply_markup=keyboard)
    await callback.answer()


@router.callback_query(
    lambda callback: bool(callback.data) and callback.data.startswith("set_goal:")
)
async def apply_goal_edit(callback: types.CallbackQuery, state: FSMContext):
    try:
        index = int(callback.data.split(":", 1)[1])
        goal = GOAL_OPTIONS[index]
    except (ValueError, IndexError):
        await callback.answer("Не понял выбор", show_alert=True)
        return

    try:
        with db_connect() as conn:
            conn.execute(
                "update public.app_user set goal=%s, updated_at=now() where telegram_id=%s",
                (goal, callback.from_user.id),
            )
    except Exception as exc:
        print(f"Goal edit error: {type(exc).__name__}: {exc}", flush=True)
        await callback.answer("Не получилось обновить цель", show_alert=True)
        return

    await callback.answer("Цель обновлена")
    await callback.message.answer(f"🎯 Новая цель: {goal}")


@router.callback_query(lambda callback: callback.data == "edit_measures")
async def start_measures_edit(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(ProfileEdit.measures)
    await callback.message.answer(
        "Введи замеры через запятую в порядке: талия, бёдра, грудь.\n\n"
        "Например: 80, 95, 92\n"
        "Можно пропустить отдельный замер: 80, -, 92\n"
        "Или напиши «Пропустить»."
    )
    await callback.answer()


@router.callback_query(lambda callback: callback.data == "toggle_reminders")
async def toggle_reminders(callback: types.CallbackQuery):
    try:
        with db_connect() as conn:
            _ensure_feature_tables(conn)
            user = conn.execute(
                "select id from public.app_user where telegram_id=%s",
                (callback.from_user.id,),
            ).fetchone()
            if user is None:
                await callback.answer("Сначала /start", show_alert=True)
                return

            row = conn.execute(
                "select enabled from public.reminder_state where user_id=%s",
                (user["id"],),
            ).fetchone()
            enabled = not (True if row is None else bool(row["enabled"]))

            conn.execute(
                """
                insert into public.reminder_state (user_id, enabled, updated_at)
                values (%s, %s, now())
                on conflict (user_id) do update
                set enabled=excluded.enabled, updated_at=now()
                """,
                (user["id"], enabled),
            )
    except Exception as exc:
        print(f"Reminder toggle error: {type(exc).__name__}: {exc}", flush=True)
        await callback.answer("Не получилось. Попробуй позже.", show_alert=True)
        return

    if enabled:
        await callback.message.answer(
            "🔔 Напоминания включены. Буду писать в 19:00, если дневник за день пуст."
        )
    else:
        await callback.message.answer("🔕 Напоминания выключены. В 19:00 больше не пишу.")

    await callback.answer("Готово")


@router.message(ProfileEdit.measures)
async def process_measures_edit(message: types.Message, state: FSMContext):
    if message.text == "👤 Мои данные":
        await state.clear()
        await show_profile(message, state)
        return

    text = (message.text or "").strip()

    if text.lower() == "пропустить":
        await state.clear()
        await message.answer("Хорошо, замеры не меняю.")
        return

    try:
        values = [value.strip() for value in text.split(",")]
        if not 1 <= len(values) <= 3:
            raise ValueError

        measurements = []
        for value in values:
            if value in ("-", "—", ""):
                measurements.append(None)
            else:
                number = float(value.replace(",", "."))
                if not 20 <= number <= 250:
                    raise ValueError
                measurements.append(number)

        measurements += [None] * (3 - len(measurements))
        waist, hips, chest = measurements

        if waist is None and hips is None and chest is None:
            raise ValueError
    except (ValueError, AttributeError):
        await message.answer(
            "Не получилось разобрать замеры.\n\n"
            "Введи значения через запятую в порядке талия, бёдра, грудь.\n"
            "Например: 80, 95, 92\n"
            "Для пропуска отдельного замера используй «-».\n"
            "Или напиши «Пропустить»."
        )
        return

    try:
        with db_connect() as conn:
            user = conn.execute(
                "select id, current_weight_kg, initial_weight_kg from public.app_user where telegram_id=%s",
                (message.from_user.id,),
            ).fetchone()

            if user is None:
                await state.clear()
                await message.answer("Не нашёл твой профиль. Попробуй начать с /start.")
                return

            weight = (
                user["current_weight_kg"]
                if user["current_weight_kg"] is not None
                else user["initial_weight_kg"]
            )

            conn.execute(
                """
                insert into public.measurement
                    (user_id, weight_kg, waist_cm, hips_cm, chest_cm, measured_at)
                values (%s, %s, %s, %s, %s, now())
                """,
                (user["id"], weight, waist, hips, chest),
            )
    except Exception as exc:
        print(f"Measurements edit error: {type(exc).__name__}: {exc}", flush=True)
        await message.answer("Не получилось сохранить замеры. Попробуй немного позже.")
        return

    await state.clear()

    parts = []
    for label, value in (("Талия", waist), ("Бёдра", hips), ("Грудь", chest)):
        if value is not None:
            parts.append(f"{label}: {value:g} см")

    await message.answer("📏 Замеры обновлены: " + ", ".join(parts))


@router.message(
    lambda message: bool(message.text)
    and not message.text.startswith("/")
    and message.text not in (
        "🍽️ Записать еду",
        "📈 Прогресс",
        "👤 Мои данные",
    )
)
async def process_food_text(message: types.Message, state: FSMContext):

    if await state.get_state() is not None:
        await message.answer(
            "Сначала закончи регистрацию, пожалуйста. "
            "После этого сможешь записывать еду."
        )
        return

    user_text = (message.text or "").strip()

    if not user_text:
        return

    # A pending screenshot confirmation takes precedence over normal chat/food routing.
    if await handle_pending_nutrition_reply(message, user_text):
        return

    profile_question = re.search(
        r"(обо мне|мои данные|мой профиль|сохран[её]нн\w+ данн|"
        r"какой у меня (рост|вес|пол|цель)|"
        r"сколько я вешу|мой рост|мой вес|моя цель)",
        user_text.lower(),
    )

    if profile_question:
        await show_profile(message, state)
        return

    if len(user_text) > 3000:
        await message.answer(
            "Сообщение получилось слишком длинным. "
            "Попробуй сократить его до 3000 символов."
        )
        return


    await _show_typing(message)

    if _is_small_talk(user_text):
        await process_nutrition_chat(message, user_text)
        return

    try:
        with db_connect() as conn:
            history = conn.execute(
                """
                select role, content
                from public.telegram_chat_message
                where telegram_id = %s
                order by created_at desc, id desc
                limit 8
                """,
                (message.from_user.id,),
            ).fetchall()

        classification_input = [
            {
                "role": item["role"],
                "content": str(item["content"] or "")[:1200],
            }
            for item in reversed(history)
        ]

        classification_input.append({
            "role": "user",
            "content": user_text,
        })

        classifier = OpenAI(api_key=OPENAI_API_KEY)

        classification = classifier.responses.create(
            model="gpt-4o-mini",
            instructions="""
Определи намерение пользователя в последнем сообщении.

Верни строго одно слово:

FOOD — пользователь сообщает, что он съел или выпил,
и хочет записать этот приём пищи.

CHAT — пользователь задаёт вопрос, обсуждает питание,
просит совет, делится переживаниями или продолжает разговор.

CLARIFY — намерение действительно непонятно.

Учитывай историю диалога.
Не считай каждое упоминание еды намерением её записать.
Если пользователь задаёт вопрос о блюде — это CHAT.
Не добавляй пояснений, только одно слово.
""",
            input=classification_input,
            max_output_tokens=16,
        )

        intent = classification.output_text.strip().upper()

    except Exception as exc:
        print(
            f"Intent classification error: {type(exc).__name__}: {exc}",
            flush=True,
        )
        await process_nutrition_chat(message, user_text)
        return

    if intent.strip().upper().startswith("FOOD"):
        pass
    else:
        await process_nutrition_chat(message, user_text)
        return

    food_text = user_text


    if not food_text:
        return

    if len(food_text) > 3000:
        await message.answer(
            "Описание получилось слишком длинным. "
            "Попробуй сократить его до 3000 символов."
        )
        return

    if not OPENAI_API_KEY or supabase is None:
        await message.answer(
            "Сервис анализа еды временно недоступен. Попробуй позже."
        )
        return

    await message.answer("Принял! Сейчас разберусь, что у тебя было на тарелке.")

    await _show_typing(message)

    try:
        prompt = FOOD_ANALYSIS_PROMPT + BUDDY_STYLE

        client = OpenAI(api_key=OPENAI_API_KEY)

        response = client.responses.create(
            model="gpt-4o-mini",
            input=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": (
                                f"{prompt}\n\n"
                                f"Описание еды от пользователя: {food_text}"
                            ),
                        }
                    ],
                }
            ],
            max_output_tokens=500,
        )

        analysis = response.output_text

        if not analysis:
            raise ValueError("Empty AI response")

        score_match = re.search(
            r"Оценка\s*:\s*(10|[1-9])\s*/\s*10",
            analysis,
            re.IGNORECASE,
        )
        balance_score = int(score_match.group(1)) if score_match else None

    except Exception as exc:
        print(
            f"Bot food text analysis error: {type(exc).__name__}: {exc}",
            flush=True,
        )
        await message.answer(
            "Не получилось проанализировать описание. "
            "Попробуй ещё раз."
        )
        return

    try:
        telegram_user = message.from_user

        with db_connect() as conn:
            db_user = conn.execute(
                "select id from public.app_user where telegram_id=%s",
                (telegram_user.id,),
            ).fetchone()

            if db_user is None:
                await message.answer(
                    "Сначала зарегистрируйся с помощью команды /start."
                )
                return

            user_id = db_user["id"]

            conn.execute(
                """
                insert into public.food_entry (
                    user_id,
                    detected_foods,
                    original_analysis,
                    balance_score,
                    ai_comment
                )
                values (%s, %s, %s, %s, %s)
                """,
                (
                    user_id,
                    Jsonb({"user_description": food_text}),
                    Jsonb({"text": analysis}),
                    balance_score,
                    analysis,
                ),
            )

            save_telegram_chat_message(
                conn, telegram_user.id, "user", food_text
            )
            save_telegram_chat_message(
                conn, telegram_user.id, "assistant", analysis
            )

        await message.answer(analysis)

    except Exception as exc:
        print(
            f"Bot food text save error: {type(exc).__name__}: {exc}",
            flush=True,
        )
        await message.answer(
            "Анализ готов, но не удалось сохранить его в дневник. "
            "Попробуй позже."
        )

def _weekly_report_period_moscow():
    now_local = datetime.now(ZoneInfo("Europe/Moscow"))
    week_start = now_local.date() - timedelta(days=now_local.weekday())
    week_end = week_start + timedelta(days=6)
    return week_start, week_end


def _weekly_report_text(profile: dict, entries: list, week_start: date, week_end: date) -> str:
    if not entries:
        return (
            f"Итоги недели {week_start:%d.%m}–{week_end:%d.%m}\n\n"
            "В дневнике пока нет записей за эту неделю. Поэтому я не могу оценить, "
            "насколько регулярно получалось питаться и как складывалась калорийность. "
            "Это не означает, что неделя прошла плохо — просто мне не хватает данных. "
            "Спасибо, что читаешь сводку. Начни со следующей недели с одной записи в день — "
            "этого уже достаточно, чтобы я увидел картину."
        )

    entries_payload = []
    scores = []
    dates_seen = set()
    daily_calories = {}
    for row in entries:
        consumed = row.get("consumed_at") or row.get("created_at")
        if hasattr(consumed, "date"):
            consumed_day = consumed.date() if isinstance(consumed, datetime) else consumed
        else:
            try:
                consumed_day = date.fromisoformat(str(consumed)[:10])
            except Exception:
                consumed_day = None
        if consumed_day:
            dates_seen.add(consumed_day)
        if row.get("balance_score") is not None:
            scores.append(float(row["balance_score"]))
        foods = row.get("detected_foods") or {}
        if isinstance(foods, dict) and foods.get("source") == "nutrition_screenshot":
            totals = foods.get("daily_totals") or (foods.get("extraction") or {}).get("daily_totals") or {}
            scope = foods.get("totals_scope") or (foods.get("extraction") or {}).get("totals_scope")
            kcal = totals.get("calories_kcal") if isinstance(totals, dict) else None
            if kcal is not None and scope == "daily" and consumed_day:
                daily_calories[consumed_day.isoformat()] = kcal
        detail = row.get("corrected_analysis") or row.get("user_correction") or row.get("ai_comment") or row.get("original_analysis") or foods
        entries_payload.append({"date": str(consumed_day) if consumed_day else None,
                                "meal_type": row.get("meal_type"), "entry": detail})

    summary = [f"Итоги недели {week_start:%d.%m}–{week_end:%d.%m}",
               f"В дневнике {len(entries)} записей за {len(dates_seen)} календарных дней.",
               "Записи показывают только то, что было внесено в дневник, а не обязательно весь рацион."]
    if scores:
        summary.append(f"Средняя оценка записанных блюд: {sum(scores)/len(scores):.1f}/10 (по {len(scores)} оценённым записям).")
    if daily_calories:
        vals = list(daily_calories.values())
        summary.append(f"В скриншотах есть явные дневные итоги калорий за {len(vals)} дней; среднее по этим дням — {sum(vals)/len(vals):.0f} ккал.")
    else:
        summary.append("Полных дневных итогов калорий в подтверждённых записях за неделю нет.")
    summary.append("Персональная норма калорий в профиле не задана, поэтому я не буду объявлять калорийность нормальной или избыточной.")

    if OPENAI_API_KEY:
        try:
            prompt = """
Составь короткий еженедельный отчёт-поддержку на русском языке.
Используй только переданные записи дневника. Не выдавай число записей за полный рацион.
Начни с похвалы: тепло и конкретно отметь, что у пользователя получилось за эту неделю —
сколько дней он вёл дневник, сколько записей сделал, какие блюда были сбалансированными.
Похвала должна опираться на переданные данные, а не быть общей фразой.
Потом мягко предложи одну возможную зону внимания, только если она реально подтверждается данными.
Тон — дружелюбный и ободряющий, можно с лёгкой улыбкой, но без подколов и осуждения.
Не ругай пользователя и не морализируй. Не оценивай калорийность как нормальную/избыточную
без персональной нормы и полных данных. Не придумывай продукты, регулярность или выводы
о здоровье. 3–5 коротких предложений.
"""
            ai = OpenAI(api_key=OPENAI_API_KEY).responses.create(
                model="gpt-4o-mini", instructions=prompt,
                input=json.dumps({"profile_goal": profile.get("goal"),
                                 "week": [str(week_start), str(week_end)],
                                 "entries": entries_payload}, ensure_ascii=False, default=str),
                max_output_tokens=450,
            )
            if ai.output_text:
                summary.append("\n" + ai.output_text.strip())
        except Exception as exc:
            print(f"Weekly report AI summary error: {type(exc).__name__}: {exc}", flush=True)
    return "\n\n".join(summary)


REMINDER_MESSAGES = (
    "🕖 19:00. Я не навязчивый, просто спрошу: а дневник сегодня видел? Записей за день нет — как будто и не ел. Напиши, что было на тарелке, и совесть будет чиста.",
    "🕖 Вечер, а в дневнике за сегодня пусто. Ты там воздухом питаешься? Напиши, что ел, — я не осужу, я запишу.",
    "🕖 19:00, а тарелка за день так и не описана. Давай, расскажи, что было, — я послушаю и оценю.",
)


@app.post("/internal/daily-reminder")
async def send_daily_reminders(
    x_weekly_report_token: str = Header(default="", alias="X-Weekly-Report-Token"),
):
    if not WEEKLY_REPORT_TOKEN or not hmac.compare_digest(x_weekly_report_token, WEEKLY_REPORT_TOKEN):
        raise HTTPException(status_code=403, detail="Invalid reminder token")
    if bot is None:
        raise HTTPException(status_code=503, detail="Telegram bot is not configured")

    moscow = ZoneInfo("Europe/Moscow")
    now_local = datetime.now(moscow)
    day_start = datetime(now_local.year, now_local.month, now_local.day, tzinfo=moscow)
    day_end = day_start + timedelta(days=1)

    sent = 0
    skipped = 0
    errors = 0

    with db_connect() as conn:
        _ensure_feature_tables(conn)
        users = conn.execute(
            "select id, telegram_id from public.app_user where telegram_id is not null and goal is not null"
        ).fetchall()

    for user in users:
        try:
            with db_connect() as conn:
                state_row = conn.execute(
                    "select enabled from public.reminder_state where user_id=%s",
                    (user["id"],),
                ).fetchone()
                if state_row is not None and not state_row["enabled"]:
                    skipped += 1
                    continue

                logged = conn.execute(
                    """select 1 from public.food_entry
                       where user_id=%s and created_at >= %s and created_at < %s
                       limit 1""",
                    (user["id"], day_start, day_end),
                ).fetchone()
                if logged:
                    skipped += 1
                    continue

                claim = conn.execute(
                    """insert into public.daily_reminder_log (user_id, day)
                       values (%s, %s)
                       on conflict (user_id, day) do nothing
                       returning user_id""",
                    (user["id"], now_local.date()),
                ).fetchone()
                if claim is None:
                    skipped += 1
                    continue

            await bot.send_message(user["telegram_id"], random.choice(REMINDER_MESSAGES))
            sent += 1
        except Exception as exc:
            errors += 1
            print(
                f"Daily reminder error for user {user.get('id')}: {type(exc).__name__}: {exc}",
                flush=True,
            )
            try:
                with db_connect() as conn:
                    conn.execute(
                        "delete from public.daily_reminder_log where user_id=%s and day=%s",
                        (user["id"], now_local.date()),
                    )
            except Exception:
                pass

    return {
        "ok": True,
        "date": str(now_local.date()),
        "sent": sent,
        "skipped": skipped,
        "errors": errors,
    }


@app.post("/internal/weekly-report")
async def send_weekly_reports(x_weekly_report_token: str = Header(default="", alias="X-Weekly-Report-Token")):
    if not WEEKLY_REPORT_TOKEN or not hmac.compare_digest(x_weekly_report_token, WEEKLY_REPORT_TOKEN):
        raise HTTPException(status_code=403, detail="Invalid weekly report token")
    if bot is None:
        raise HTTPException(status_code=503, detail="Telegram bot is not configured")

    week_start, week_end = _weekly_report_period_moscow()
    sent = 0
    skipped = 0
    errors = 0
    with db_connect() as conn:
        users = conn.execute(
            "select id, telegram_id, gender, height_cm, current_weight_kg, target_weight_kg, goal from public.app_user where telegram_id is not null"
        ).fetchall()

    for profile in users:
        try:
            # A unique log row prevents duplicate reports if the cron request is repeated.
            with db_connect() as conn:
                claim = conn.execute(
                    """insert into public.weekly_report_log (user_id, week_start, status, started_at)
                       values (%s,%s,'processing',now())
                       on conflict (user_id, week_start) do nothing returning id""",
                    (profile["id"], week_start),
                ).fetchone()
                if claim is None:
                    stale = conn.execute(
                        """update public.weekly_report_log set status='processing', started_at=now(), error=null
                           where user_id=%s and week_start=%s
                             and (status='failed' or (status='processing' and started_at < now() - interval '30 minutes'))
                           returning id""",
                        (profile["id"], week_start),
                    ).fetchone()
                    if stale is None:
                        skipped += 1
                        continue

                entries = conn.execute(
                    """select created_at, consumed_at, meal_type, detected_foods,
                              original_analysis, user_correction, corrected_analysis,
                              balance_score, ai_comment
                       from public.food_entry
                       where user_id=%s and (
                           (coalesce(detected_foods->>'source','') = 'nutrition_screenshot' and consumed_at between %s and %s)
                           or (coalesce(detected_foods->>'source','') <> 'nutrition_screenshot'
                               and created_at::date between %s and %s)
                       )
                       order by coalesce(consumed_at, created_at::date), created_at""",
                    (profile["id"], week_start, week_end, week_start, week_end),
                ).fetchall()
            report = _weekly_report_text(profile, entries, week_start, week_end)
            await bot.send_message(profile["telegram_id"], report)
            with db_connect() as conn:
                conn.execute(
                    "update public.weekly_report_log set status='sent', sent_at=now(), error=null where user_id=%s and week_start=%s",
                    (profile["id"], week_start),
                )
            sent += 1
        except Exception as exc:
            errors += 1
            print(f"Weekly report send error for user {profile.get('id')}: {type(exc).__name__}: {exc}", flush=True)
            try:
                with db_connect() as conn:
                    conn.execute(
                        "update public.weekly_report_log set status='failed', error=%s where user_id=%s and week_start=%s",
                        (str(exc)[:1000], profile["id"], week_start),
                    )
            except Exception:
                pass

    return {"ok": True, "week_start": str(week_start), "week_end": str(week_end),
            "sent": sent, "skipped": skipped, "errors": errors}


dp.include_router(router)
@app.on_event("startup")
async def setup_telegram_webhook():
    try:
        with db_connect() as conn:
            _ensure_feature_tables(conn)
    except Exception as exc:
        print(f"Feature tables init error: {type(exc).__name__}: {exc}", flush=True)

    if bot is None:
        print("Telegram bot is not configured", flush=True)
        return

    if not TELEGRAM_WEBHOOK_SECRET:
        print("Telegram webhook secret is missing", flush=True)
        return

    await bot.set_webhook(
        url="https://tarelka-mini-app.onrender.com/telegram/webhook",
        secret_token=TELEGRAM_WEBHOOK_SECRET,
        drop_pending_updates=False,
    )

    print("Telegram webhook configured", flush=True)

# ==================== WEBHOOK: ОТВЕЧАЕМ СРАЗУ, РАБОТАЕМ В ФОНЕ ====================
# Раньше вся обработка шла внутри HTTP-запроса. Telegram ждёт ответ около 60 секунд,
# и если бот не успел (медленная модель, холодный старт Render) — присылает ТО ЖЕ
# сообщение ещё раз. Отсюда были двойные ответы и «сам себе отменил запись».
# Теперь: мгновенный 200 OK, работа в фоне и защита от повторов по update_id.

_SEEN_UPDATES: dict = {}
_SEEN_UPDATES_TTL = 900.0


def _remember_update(update_id) -> bool:
    """True — обновление новое. False — уже видели, это повтор от Telegram."""
    now = time.monotonic()
    for key, stamp in list(_SEEN_UPDATES.items()):
        if now - stamp > _SEEN_UPDATES_TTL:
            _SEEN_UPDATES.pop(key, None)
    try:
        key = int(update_id)
    except (TypeError, ValueError):
        return True
    if key in _SEEN_UPDATES:
        print(f"Duplicate update ignored: {key}", flush=True)
        return False
    _SEEN_UPDATES[key] = now
    return True


async def _process_telegram_update(data: dict) -> None:
    try:
        update = types.Update.model_validate(data, context={"bot": bot})
        await dp.feed_update(bot, update)
    except Exception as exc:
        print(f"Telegram update error: {type(exc).__name__}: {exc}", flush=True)


# Сообщения обрабатываются строго по очереди: фото, потом правка к нему —
# а не наоборот, как могло случиться с параллельными фоновыми задачами.
_UPDATE_QUEUE: asyncio.Queue | None = None
_QUEUE_WORKER: asyncio.Task | None = None


async def _update_worker(queue: asyncio.Queue) -> None:
    while True:
        data = await queue.get()
        try:
            await _process_telegram_update(data)
        except Exception as exc:
            print(f"Update worker error: {type(exc).__name__}: {exc}", flush=True)
        finally:
            queue.task_done()


def _enqueue_update(data: dict) -> None:
    global _UPDATE_QUEUE, _QUEUE_WORKER
    if _UPDATE_QUEUE is None:
        _UPDATE_QUEUE = asyncio.Queue()
    if _QUEUE_WORKER is None or _QUEUE_WORKER.done():
        _QUEUE_WORKER = asyncio.create_task(_update_worker(_UPDATE_QUEUE))
    _UPDATE_QUEUE.put_nowait(data)


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    if bot is None:
        return {"ok": True}

    secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not TELEGRAM_WEBHOOK_SECRET or not hmac.compare_digest(secret, TELEGRAM_WEBHOOK_SECRET):
        raise HTTPException(status_code=403, detail="Invalid webhook secret")

    try:
        data = await request.json()
    except Exception as exc:
        print(f"Telegram webhook json error: {type(exc).__name__}: {exc}", flush=True)
        return {"ok": True}

    if _remember_update(data.get("update_id")):
        _enqueue_update(data)

    return {"ok": True}
