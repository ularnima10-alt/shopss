import os, json, hmac, hashlib, sqlite3, asyncio
from urllib.parse import parse_qsl
from aiohttp import web, ClientSession
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo, Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBAPP = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
ADMINS = [int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x]
CARD = os.getenv("CARD_NUMBER", "-")
OWNER = os.getenv("CARD_OWNER", "-")
if not TOKEN or not WEBAPP.startswith("https://"):
    raise SystemExit("BOT_TOKEN va WEBAPP_URL (https://...) Environment'da bo'lishi kerak")

db = sqlite3.connect(os.getenv("DB_PATH", "shop.db"), check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
create table if not exists products(id integer primary key autoincrement, name text, price integer, cat text, photo text);
create table if not exists orders(id integer primary key autoincrement, uid integer, name text, phone text,
  address text, items text, total integer, status text default 'new');
""")

bot = Bot(TOKEN)
dp = Dispatcher()
r = Router()
dp.include_router(r)
isadmin = F.from_user.id.in_(ADMINS)
STAT = {"pack": "📦 Yig'ilyapti", "ship": "🚚 Yetkazilyapti", "done": "🎁 Topshirildi", "cancel": "❌ Bekor"}


class Add(StatesGroup):
    name = State(); price = State(); cat = State(); photo = State()


def pay_text(o):
    return f"💳 Karta: {CARD}\n👤 {OWNER}\n💰 Summa: {o['total']:,} so'm\n\nTo'lovni qilib, chek rasmini shu yerga yuboring."


def summary(o):
    lines = "\n".join(f"• {i['name']} × {i['qty']}" for i in json.loads(o["items"]))
    return f"🧾 Buyurtma #{o['id']}\n{lines}\nJami: {o['total']:,} so'm\n👤 {o['name']} {o['phone']}\n📍 {o['address']}"


def kb_check(i):
    b = InlineKeyboardBuilder()
    b.button(text="✅ Bajarildi", callback_data=f"ok:{i}")
    b.button(text="❌ Bajarilmadi", callback_data=f"no:{i}")
    return b.as_markup()


def kb_status(i):
    b = InlineKeyboardBuilder()
    for k, t in STAT.items():
        b.button(text=t, callback_data=f"st:{i}:{k}")
    return b.adjust(2).as_markup()


def get_order(i):
    return db.execute("select * from orders where id=?", (i,)).fetchone()


@r.message(CommandStart())
async def start(m: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🛍 Do'konni ochish", web_app=WebAppInfo(url=WEBAPP))]])
    await m.answer("panssshop 🏠\nUy uchun kerakli narsalar. Do'konni oching va tanlang:", reply_markup=kb)


@r.message(Command("admin"), isadmin)
async def admin(m: Message):
    await m.answer("/add — tovar qo'shish\n/list — tovarlar\n/del ID — tovarni o'chirish\n/orders — oxirgi buyurtmalar")


@r.message(Command("add"), isadmin)
async def add1(m: Message, state: FSMContext):
    await state.set_state(Add.name); await m.answer("Tovar nomi:")


@r.message(Add.name)
async def add2(m: Message, state: FSMContext):
    await state.update_data(name=m.text); await state.set_state(Add.price); await m.answer("Narxi (so'mda, raqam):")


@r.message(Add.price)
async def add3(m: Message, state: FSMContext):
    if not (m.text or "").isdigit():
        return await m.answer("Faqat raqam yozing.")
    await state.update_data(price=int(m.text)); await state.set_state(Add.cat)
    await m.answer("Turi (masalan: Oshxona, Hammom, Tozalash):")


@r.message(Add.cat)
async def add4(m: Message, state: FSMContext):
    await state.update_data(cat=m.text); await state.set_state(Add.photo); await m.answer("Rasm yuboring:")


@r.message(Add.photo, F.photo)
async def add5(m: Message, state: FSMContext):
    d = await state.get_data(); await state.clear()
    db.execute("insert into products(name,price,cat,photo) values(?,?,?,?)", (d["name"], d["price"], d["cat"], m.photo[-1].file_id))
    db.commit(); await m.answer("✅ Tovar qo'shildi")


@r.message(Command("list"), isadmin)
async def lst(m: Message):
    rows = db.execute("select * from products").fetchall()
    await m.answer("\n".join(f"{p['id']}. {p['name']} — {p['price']:,} ({p['cat']})" for p in rows) or "Tovar yo'q")


@r.message(Command("del"), isadmin)
async def dele(m: Message):
    arg = (m.text or "").split()[-1]
    if arg.isdigit():
        db.execute("delete from products where id=?", (arg,)); db.commit(); await m.answer("🗑 O'chirildi")


@r.message(Command("orders"), isadmin)
async def orders(m: Message):
    for o in db.execute("select * from orders order by id desc limit 10").fetchall():
        await m.answer(summary(o) + f"\nHolat: {o['status']}", reply_markup=kb_status(o["id"]))


@r.message(F.photo)
async def receipt(m: Message):
    if m.from_user.id in ADMINS:
        return
    o = db.execute("select * from orders where uid=? and status='new' order by id desc", (m.from_user.id,)).fetchone()
    if not o:
        return await m.answer("Avval do'kondan buyurtma bering.")
    db.execute("update orders set status='check' where id=?", (o["id"],)); db.commit()
    for a in ADMINS:
        await bot.send_photo(a, m.photo[-1].file_id, caption=summary(o), reply_markup=kb_check(o["id"]))
    await m.answer("Chek yuborildi. Admin tasdiqlashini kuting ✅")


@r.callback_query(F.data.startswith("ok:"), isadmin)
async def ok(c: CallbackQuery):
    o = get_order(c.data.split(":")[1])
    db.execute("update orders set status='paid' where id=?", (o["id"],)); db.commit()
    await bot.send_message(o["uid"], f"✅ #{o['id']} to'lovi tasdiqlandi. Rahmat!")
    await c.message.edit_reply_markup(reply_markup=kb_status(o["id"])); await c.answer()


@r.callback_query(F.data.startswith("no:"), isadmin)
async def no(c: CallbackQuery):
    o = get_order(c.data.split(":")[1])
    db.execute("update orders set status='new' where id=?", (o["id"],)); db.commit()
    await bot.send_message(o["uid"], f"❌ #{o['id']} to'lovi tasdiqlanmadi.\n\n" + pay_text(o))
    await c.message.edit_reply_markup(reply_markup=None); await c.answer("Rad etildi")


@r.callback_query(F.data.startswith("st:"), isadmin)
async def st(c: CallbackQuery):
    _, i, k = c.data.split(":")
    db.execute("update orders set status=? where id=?", (k, i)); db.commit()
    await bot.send_message(get_order(i)["uid"], f"Buyurtma #{i}: {STAT[k]}")
    await c.answer(STAT[k])


# ---------- web server ----------
def check(init):
    d = dict(parse_qsl(init)); h = d.pop("hash", "")
    s = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if not h or not hmac.compare_digest(hmac.new(key, s.encode(), hashlib.sha256).hexdigest(), h):
        return None
    return json.loads(d["user"])


async def api_products(_):
    return web.json_response([dict(p) for p in db.execute("select id,name,price,cat from products order by id desc")])


async def api_photo(req):
    p = db.execute("select photo from products where id=?", (req.match_info["id"],)).fetchone()
    if not p:
        raise web.HTTPNotFound()
    f = await bot.get_file(p[0]); buf = await bot.download_file(f.file_path)
    return web.Response(body=buf.read(), content_type="image/jpeg", headers={"Cache-Control": "public,max-age=86400"})


async def api_order(req):
    d = await req.json(); u = check(d.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=403)
    items, total = [], 0
    for it in d.get("items", []):
        p = db.execute("select * from products where id=?", (int(it["id"]),)).fetchone()
        q = int(it["qty"])
        if p and q > 0:
            items.append({"name": p["name"], "qty": q}); total += p["price"] * q
    if not items:
        return web.json_response({"error": "empty"}, status=400)
    cur = db.execute("insert into orders(uid,name,phone,address,items,total) values(?,?,?,?,?,?)",
                     (u["id"], d.get("name", "")[:60], d.get("phone", "")[:30], d.get("address", "")[:200], json.dumps(items), total))
    db.commit(); o = get_order(cur.lastrowid)
    await bot.send_message(u["id"], summary(o) + "\n\n" + pay_text(o))
    for a in ADMINS:
        await bot.send_message(a, "🆕 Yangi buyurtma\n" + summary(o))
    return web.json_response({"ok": True, "id": o["id"]})


async def pinger():
    async with ClientSession() as s:
        while True:
            await asyncio.sleep(300)
            try:
                await s.get(WEBAPP + "/health")
            except Exception:
                pass


async def main():
    app = web.Application()
    app.add_routes([
        web.get("/", lambda _: web.FileResponse("webapp/index.html")),
        web.get("/health", lambda _: web.Response(text="ok")),
        web.get("/api/products", api_products),
        web.get("/photo/{id}", api_photo),
        web.post("/api/order", api_order),
    ])
    runner = web.AppRunner(app); await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", 10000))).start()
    asyncio.create_task(pinger())
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


asyncio.run(main())
