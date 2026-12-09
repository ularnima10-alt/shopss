import os, re, json, html, hmac, time, sqlite3, asyncio, hashlib, logging, tempfile
from urllib.parse import parse_qsl, urlparse, quote
from aiohttp import web, ClientSession
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (InlineKeyboardButton, WebAppInfo, Message, CallbackQuery, FSInputFile,
                           BotCommand, BotCommandScopeChat, MenuButtonWebApp)
from aiogram.utils.keyboard import InlineKeyboardBuilder

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("shop")

# ---------- config ----------
TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBAPP = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
API = (os.getenv("API_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
ADMINS = [int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x]
CARD, OWNER = os.getenv("CARD_NUMBER", "-"), os.getenv("CARD_OWNER", "-")
SHOP = os.getenv("SHOP_NAME", "panssshop")
SUPPORT = os.getenv("SUPPORT", "").lstrip("@")
DB_PATH = os.getenv("DB_PATH", "shop.db")
if not TOKEN or not WEBAPP.startswith("https://"):
    raise SystemExit("BOT_TOKEN va WEBAPP_URL (https://...) Environment'da bo'lishi kerak")
u_ = urlparse(WEBAPP)
ORIGIN = f"{u_.scheme}://{u_.netloc}"

# ---------- database ----------
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row


def init_db():
    db.executescript("""
    create table if not exists products(id integer primary key autoincrement, name text, price integer,
      cat text, photo text, descr text default '', active integer default 1);
    create table if not exists orders(id integer primary key autoincrement, uid integer, name text, phone text,
      address text, items text, total integer, status text default 'new', created integer default 0);
    create table if not exists users(id integer primary key, name text, joined integer);
    """)
    for t, c in (("products", "descr text default ''"), ("products", "active integer default 1"),
                 ("orders", "created integer default 0")):
        try:
            db.execute(f"alter table {t} add column {c}")
        except sqlite3.OperationalError:
            pass
    db.commit()


init_db()

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
r = Router()
dp.include_router(r)
isadmin = F.from_user.id.in_(ADMINS)

STAT = {"new": "⏳ To'lov kutilmoqda", "check": "🔍 Chek tekshirilmoqda", "paid": "✅ To'langan",
        "pack": "📦 Yig'ilyapti", "ship": "🚚 Yetkazilyapti", "done": "🎁 Topshirildi", "cancel": "❌ Bekor qilindi"}
ADM_ST = ("pack", "ship", "done", "cancel")


class Add(StatesGroup):
    name = State(); price = State(); cat = State(); descr = State(); photo = State()


class Bc(StatesGroup):
    msg = State()


# ---------- helpers ----------
esc = html.escape


def money(n):
    return f"{n:,}".replace(",", " ") + " so'm"


def shop_url():
    return WEBAPP + "/" + (f"?api={quote(API, safe='')}" if API else "")


def get_order(i):
    return db.execute("select * from orders where id=?", (i,)).fetchone()


def pay_text(o):
    return (f"💳 <b>To'lov uchun karta</b>\n<code>{esc(CARD)}</code>\n👤 {esc(OWNER)}\n"
            f"💰 Summa: <b>{money(o['total'])}</b>\n\nTo'lovni amalga oshirib, <b>chek rasmini</b> shu chatga yuboring.")


def summary(o):
    lines = "\n".join(f"• {esc(i['name'])} × {i['qty']}" for i in json.loads(o["items"]))
    return (f"🧾 <b>Buyurtma #{o['id']}</b>\n{lines}\n\n💰 Jami: <b>{money(o['total'])}</b>\n"
            f"👤 {esc(o['name'])}\n📞 {esc(o['phone'])}\n📍 {esc(o['address'])}\n📌 {STAT.get(o['status'], o['status'])}")


async def safe(uid, text, **kw):
    try:
        await bot.send_message(uid, text, **kw)
    except Exception as e:
        log.warning("send failed %s: %s", uid, e)


def kb_home():
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="🛍 Do'konni ochish", web_app=WebAppInfo(url=shop_url())))
    row = [InlineKeyboardButton(text="📦 Buyurtmalarim", callback_data="my")]
    if SUPPORT:
        row.append(InlineKeyboardButton(text="☎️ Aloqa", url=f"https://t.me/{SUPPORT}"))
    b.row(*row)
    return b.as_markup()


def kb_admin():
    b = InlineKeyboardBuilder()
    for t, d in (("➕ Tovar qo'shish", "a:add"), ("📋 Tovarlar", "a:list"), ("📦 Buyurtmalar", "a:orders"),
                 ("📊 Statistika", "a:stats"), ("📢 Xabar tarqatish", "a:bc"), ("💾 Backup", "a:backup")):
        b.button(text=t, callback_data=d)
    return b.adjust(2).as_markup()


def kb_check(i):
    b = InlineKeyboardBuilder()
    b.button(text="✅ Tasdiqlash", callback_data=f"ok:{i}")
    b.button(text="❌ Rad etish", callback_data=f"no:{i}")
    return b.as_markup()


def kb_status(i):
    b = InlineKeyboardBuilder()
    for k in ADM_ST:
        b.button(text=STAT[k], callback_data=f"st:{i}:{k}")
    return b.adjust(2).as_markup()


def stats():
    q = lambda s, *a: db.execute(s, a).fetchone()[0] or 0
    day = int(time.time()) - 86400
    ok = "status in ('paid','pack','ship','done')"
    pending = q("select count(*) from orders where status='check'")
    return (f"📊 <b>Statistika</b>\n\n👥 Mijozlar: {q('select count(*) from users')}\n"
            f"🛍 Tovarlar: {q('select count(*) from products')}\n"
            f"📦 Buyurtmalar: {q('select count(*) from orders')} (24 soat: {q('select count(*) from orders where created>?', day)})\n"
            f"🔍 Chek kutilmoqda: {pending}\n"
            f"💰 Daromad: {money(q(f'select sum(total) from orders where {ok}'))} "
            f"(24 soat: {money(q(f'select sum(total) from orders where {ok} and created>?', day))})")


def make_backup():
    path = os.path.join(tempfile.gettempdir(), "shop_backup.db")
    dst = sqlite3.connect(path)
    db.backup(dst)
    dst.close()
    return path


async def send_backup(chat, silent=False):
    await bot.send_document(chat, FSInputFile(make_backup(), filename=f"shop-{time.strftime('%Y%m%d-%H%M')}.db"),
                            caption="💾 Backup. Qayta tiklash: shu faylni botga <code>/restore</code> izohi bilan yuboring.",
                            disable_notification=silent)


# ---------- customer ----------
@r.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear(); await m.answer("Bekor qilindi.")


@r.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    db.execute("insert or ignore into users values(?,?,?)", (m.from_user.id, m.from_user.full_name, int(time.time())))
    db.commit()
    await m.answer(f"<b>{esc(SHOP)}</b> 🏠\nUy uchun kerakli narsalar — tez va qulay.\n\n"
                   "Do'konni oching, tovarlarni tanlang va buyurtma bering 👇", reply_markup=kb_home())


async def send_my(uid):
    rows = db.execute("select * from orders where uid=? order by id desc limit 5", (uid,)).fetchall()
    if not rows:
        return await safe(uid, "Hali buyurtmangiz yo'q. Do'kondan tanlang 🛍", reply_markup=kb_home())
    for o in rows:
        await safe(uid, summary(o) + ("\n\n" + pay_text(o) if o["status"] == "new" else ""))


@r.message(Command("my"))
async def my_cmd(m: Message):
    await send_my(m.from_user.id)


@r.callback_query(F.data == "my")
async def my_cb(c: CallbackQuery):
    await c.answer(); await send_my(c.from_user.id)


# ---------- admin: panel ----------
@r.message(Command("admin"), isadmin)
async def admin(m: Message):
    await m.answer("🛠 <b>Admin panel</b>", reply_markup=kb_admin())


async def show_products(m: Message):
    rows = db.execute("select * from products order by id desc limit 50").fetchall()
    if not rows:
        return await m.answer("Tovar yo'q. /admin → ➕ Tovar qo'shish")
    b = InlineKeyboardBuilder()
    for p in rows:
        b.button(text=f"🗑 {p['id']}. {p['name'][:22]}", callback_data=f"pd:{p['id']}")
    txt = "\n".join(f"{p['id']}. {esc(p['name'])} — {money(p['price'])} ({esc(p['cat'])})" for p in rows)
    await m.answer("📋 <b>Tovarlar</b> (o'chirish uchun bosing)\n\n" + txt, reply_markup=b.adjust(1).as_markup())


async def show_orders(m: Message):
    rows = db.execute("select * from orders order by id desc limit 10").fetchall()
    if not rows:
        return await m.answer("Buyurtma yo'q.")
    for o in rows:
        await m.answer(summary(o), reply_markup=kb_status(o["id"]))


@r.callback_query(F.data.startswith("a:"), isadmin)
async def a_menu(c: CallbackQuery, state: FSMContext):
    act, m = c.data[2:], c.message
    await c.answer()
    if act == "add":
        await state.set_state(Add.name); await m.answer("Tovar nomi: (bekor qilish: /cancel)")
    elif act == "list":
        await show_products(m)
    elif act == "orders":
        await show_orders(m)
    elif act == "stats":
        await m.answer(stats())
    elif act == "bc":
        await state.set_state(Bc.msg)
        await m.answer("Barcha mijozlarga yuboriladigan xabarni yuboring (matn yoki rasm). Bekor qilish: /cancel")
    elif act == "backup":
        await send_backup(m.chat.id)


@r.callback_query(F.data.startswith("pd:"), isadmin)
async def pdel(c: CallbackQuery):
    db.execute("delete from products where id=?", (int(c.data[3:]),)); db.commit()
    await c.answer("O'chirildi")
    await c.message.delete(); await show_products(c.message)


# ---------- admin: add product ----------
@r.message(Add.name, F.text)
async def add_name(m: Message, state: FSMContext):
    await state.update_data(name=m.text.strip()[:80]); await state.set_state(Add.price)
    await m.answer("Narxi (so'mda, faqat raqam):")


@r.message(Add.price, F.text)
async def add_price(m: Message, state: FSMContext):
    t = m.text.replace(" ", "")
    if not t.isdigit() or int(t) <= 0:
        return await m.answer("Faqat raqam yozing, masalan: 45000")
    await state.update_data(price=int(t)); await state.set_state(Add.cat)
    await m.answer("Turi (masalan: Oshxona, Hammom, Tozalash):")


@r.message(Add.cat, F.text)
async def add_cat(m: Message, state: FSMContext):
    await state.update_data(cat=m.text.strip()[:30]); await state.set_state(Add.descr)
    await m.answer("Qisqa tavsif (yoki <code>-</code> yozing, o'tkazib yuborish uchun):")


@r.message(Add.descr, F.text)
async def add_descr(m: Message, state: FSMContext):
    await state.update_data(descr="" if m.text.strip() == "-" else m.text.strip()[:120])
    await state.set_state(Add.photo); await m.answer("Tovar rasmini yuboring:")


@r.message(Add.photo, F.photo)
async def add_photo(m: Message, state: FSMContext):
    d = await state.get_data(); await state.clear()
    db.execute("insert into products(name,price,cat,descr,photo) values(?,?,?,?,?)",
               (d["name"], d["price"], d["cat"], d["descr"], m.photo[-1].file_id))
    db.commit()
    await m.answer(f"✅ Qo'shildi: <b>{esc(d['name'])}</b> — {money(d['price'])}", reply_markup=kb_admin())


@r.message(Add.photo)
async def add_photo_bad(m: Message):
    await m.answer("Iltimos, rasm yuboring (fayl emas, oddiy rasm).")


# ---------- admin: broadcast / backup ----------
@r.message(Bc.msg)
async def bc(m: Message, state: FSMContext):
    await state.clear()
    ids = [x[0] for x in db.execute("select id from users")]
    ok = 0
    for i in ids:
        try:
            await m.copy_to(i); ok += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)
    await m.answer(f"📢 Yuborildi: {ok}/{len(ids)}")


@r.message(F.document, F.caption.startswith("/restore"), isadmin)
async def restore(m: Message):
    path = os.path.join(tempfile.gettempdir(), "restore.db")
    await bot.download(m.document, destination=path)
    try:
        src = sqlite3.connect(path)
        src.execute("select count(*) from products"); src.execute("select count(*) from orders")
        src.backup(db); src.close()
    except Exception as e:
        return await m.answer(f"❌ Fayl yaroqsiz: {esc(str(e))}")
    init_db(); await m.answer("✅ Ma'lumotlar tiklandi.")


# ---------- payment receipts & order status ----------
@r.message(F.photo)
async def receipt(m: Message):
    if m.from_user.id in ADMINS:
        return
    o = db.execute("select * from orders where uid=? and status='new' order by id desc", (m.from_user.id,)).fetchone()
    if not o:
        return await m.answer("Avval do'kondan buyurtma bering 🛍", reply_markup=kb_home())
    db.execute("update orders set status='check' where id=?", (o["id"],)); db.commit()
    o = get_order(o["id"])
    for a in ADMINS:
        try:
            await bot.send_photo(a, m.photo[-1].file_id, caption=summary(o), reply_markup=kb_check(o["id"]))
        except Exception as e:
            log.warning("admin send failed %s: %s", a, e)
    await m.answer("✅ Chek qabul qilindi. Admin tasdiqlashini kuting.")


@r.callback_query(F.data.startswith("ok:"), isadmin)
async def ok(c: CallbackQuery):
    o = get_order(c.data.split(":")[1])
    if not o:
        return await c.answer("Topilmadi")
    db.execute("update orders set status='paid' where id=?", (o["id"],)); db.commit()
    await safe(o["uid"], f"✅ <b>#{o['id']}</b> to'lovi tasdiqlandi. Rahmat! Buyurtmangiz tayyorlanadi.")
    await c.message.edit_reply_markup(reply_markup=kb_status(o["id"])); await c.answer("Tasdiqlandi")


@r.callback_query(F.data.startswith("no:"), isadmin)
async def no(c: CallbackQuery):
    o = get_order(c.data.split(":")[1])
    if not o:
        return await c.answer("Topilmadi")
    db.execute("update orders set status='new' where id=?", (o["id"],)); db.commit()
    await safe(o["uid"], f"❌ <b>#{o['id']}</b> to'lovi tasdiqlanmadi. Chekni qayta yuboring.\n\n" + pay_text(o))
    await c.message.edit_reply_markup(reply_markup=None); await c.answer("Rad etildi")


@r.callback_query(F.data.startswith("st:"), isadmin)
async def st(c: CallbackQuery):
    _, i, k = c.data.split(":")
    o = get_order(i)
    if not o or k not in STAT:
        return await c.answer("Xato")
    db.execute("update orders set status=? where id=?", (k, i)); db.commit()
    await safe(o["uid"], f"Buyurtma <b>#{i}</b>: {STAT[k]}")
    await c.answer(STAT[k])


# ---------- web API ----------
def check(init):
    d = dict(parse_qsl(init)); h = d.pop("hash", "")
    s = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if not h or not hmac.compare_digest(hmac.new(key, s.encode(), hashlib.sha256).hexdigest(), h):
        return None
    try:
        if time.time() - int(d.get("auth_date", "0")) > 86400:
            return None
        return json.loads(d["user"])
    except Exception:
        return None


@web.middleware
async def cors(req, handler):
    if req.method == "OPTIONS":
        resp = web.Response()
    else:
        try:
            resp = await handler(req)
        except web.HTTPException as e:
            resp = e
    resp.headers.update({"Access-Control-Allow-Origin": ORIGIN, "Access-Control-Allow-Headers": "Content-Type",
                         "Access-Control-Allow-Methods": "GET,POST,OPTIONS"})
    return resp


async def index(_):
    return web.FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html"))


async def health(_):
    return web.Response(text="ok")


async def api_products(_):
    rows = db.execute("select id,name,price,cat,descr from products where active=1 order by id desc")
    return web.json_response({"shop": SHOP, "products": [dict(p) for p in rows]})


PHOTO = {}


async def api_photo(req):
    try:
        p = db.execute("select photo from products where id=?", (int(req.match_info["id"]),)).fetchone()
    except ValueError:
        p = None
    if not p:
        raise web.HTTPNotFound()
    if p[0] not in PHOTO:
        f = await bot.get_file(p[0]); buf = await bot.download_file(f.file_path)
        if len(PHOTO) > 200:
            PHOTO.clear()
        PHOTO[p[0]] = buf.read()
    return web.Response(body=PHOTO[p[0]], content_type="image/jpeg", headers={"Cache-Control": "public,max-age=86400"})


PHONE = re.compile(r"^\+?[\d\s\-()]{9,20}$")


async def api_order(req):
    try:
        d = await req.json()
    except Exception:
        return web.json_response({"error": "bad"}, status=400)
    u = check(str(d.get("initData", "")))
    if not u:
        return web.json_response({"error": "auth"}, status=403)
    name, phone, addr = (str(d.get(k, "")).strip() for k in ("name", "phone", "address"))
    if len(name) < 2 or not PHONE.match(phone) or len(addr) < 5:
        return web.json_response({"error": "data"}, status=400)
    if db.execute("select count(*) from orders where uid=? and status='new'", (u["id"],)).fetchone()[0] >= 3:
        return web.json_response({"error": "limit"}, status=429)
    items, total = [], 0
    for it in list(d.get("items", []))[:40]:
        try:
            pid, q = int(it["id"]), int(it["qty"])
        except Exception:
            continue
        p = db.execute("select * from products where id=? and active=1", (pid,)).fetchone()
        if p and 0 < q <= 99:
            items.append({"name": p["name"], "qty": q}); total += p["price"] * q
    if not items:
        return web.json_response({"error": "empty"}, status=400)
    cur = db.execute("insert into orders(uid,name,phone,address,items,total,created) values(?,?,?,?,?,?,?)",
                     (u["id"], name[:60], phone[:30], addr[:200], json.dumps(items), total, int(time.time())))
    db.commit(); o = get_order(cur.lastrowid)
    await safe(u["id"], summary(o) + "\n\n" + pay_text(o))
    for a in ADMINS:
        await safe(a, "🆕 <b>Yangi buyurtma</b>\n" + summary(o))
    return web.json_response({"ok": True, "id": o["id"]})


async def maintenance():
    tick = 0
    async with ClientSession() as s:
        while True:
            await asyncio.sleep(600); tick += 1
            if API:
                try:
                    await s.get(API + "/health")
                except Exception:
                    pass
            if tick % 36 == 0 and ADMINS:  # har ~6 soatda jim backup
                try:
                    await send_backup(ADMINS[0], silent=True)
                except Exception as e:
                    log.warning("backup failed: %s", e)


async def main():
    app = web.Application(middlewares=[cors])
    app.add_routes([web.get("/", index), web.get("/health", health), web.get("/api/products", api_products),
                    web.get("/photo/{id}", api_photo), web.post("/api/order", api_order),
                    web.options("/{tail:.*}", health)])
    runner = web.AppRunner(app); await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", 10000))).start()
    await bot.delete_webhook(drop_pending_updates=True)
    try:
        base = [BotCommand(command="start", description="Bosh menyu"), BotCommand(command="my", description="Buyurtmalarim")]
        await bot.set_my_commands(base)
        for a in ADMINS:
            try:
                await bot.set_my_commands(base + [BotCommand(command="admin", description="Admin panel")],
                                          scope=BotCommandScopeChat(chat_id=a))
            except Exception:
                pass
        await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="🛍 Do'kon", web_app=WebAppInfo(url=shop_url())))
    except Exception as e:
        log.warning("menu setup failed: %s", e)
    asyncio.create_task(maintenance())
    log.info("Bot ishga tushdi")
    await dp.start_polling(bot)


asyncio.run(main())
