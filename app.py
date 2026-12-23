from flask import (
    Flask,
    Response,
    abort,
    flash,
    redirect,
    request,
    send_from_directory,
    session,
    url_for,
)
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from datetime import datetime, timedelta, timezone
import io
import os
import re
import secrets
import tempfile
import uuid
from hmac import compare_digest
from markupsafe import Markup, escape
from sqlalchemy import and_, or_, text, update
from sqlalchemy.exc import IntegrityError
from werkzeug.datastructures import FileStorage
from werkzeug.security import check_password_hash, generate_password_hash

from flask_admin import Admin, AdminIndexView, expose
from flask_admin.contrib.sqla import ModelView
from flask_admin.contrib.sqla.filters import BaseSQLAFilter, BooleanEqualFilter, FilterEqual
from flask_admin.form import BaseForm
from PIL import Image, UnidentifiedImageError
from wtforms import BooleanField, HiddenField, IntegerField, StringField, TextAreaField
from wtforms.fields import FileField
from wtforms.validators import (
    InputRequired,
    Length,
    NumberRange,
    Optional,
    ValidationError,
)

import zarinpal

app = Flask(__name__)
DATABASE_URI = os.environ.get("SHOP_DATABASE_URI", "sqlite:///shop.db")
app.config["SQLALCHEMY_DATABASE_URI"] = DATABASE_URI
if DATABASE_URI.startswith("sqlite"):
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"connect_args": {"timeout": 30}}
app.config["SECRET_KEY"] = app.config.get("SECRET_KEY") or os.environ["SHOP_SECRET_KEY"]
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SHOP_COOKIE_SECURE") == "1"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)
db = SQLAlchemy(app)
migrate = Migrate(app, db)
SHIPPING_FEE = 30000
PHONE_RE = re.compile(r"^09\d{9}$")
DIGIT_TRANSLATION = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

# All order/product prices in this project are in Toman.
RIAL_PER_TOMAN = 10
MIN_PAYMENT_RIAL = 1000
MAX_PAYMENT_RIAL = 10**15
MAX_PRICE_TOMAN = 10**12
MAX_STOCK = 10**9
DEFAULT_LOW_STOCK_THRESHOLD = 5
ORDER_SHIPPING_STATUSES = ("unfulfilled", "processing", "shipped")
DEFAULT_UPLOAD_MAX_BYTES = 2 * 1024 * 1024
MAX_UPLOAD_MAX_BYTES = 20 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000
ALLOWED_IMAGE_FORMATS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}

ACTIVE_PAYMENT_STATUSES = (
    "created",
    "pending",
    "verifying",
    "verification_pending",
    "request_unknown",
)
PAYMENT_STATUSES = ACTIVE_PAYMENT_STATUSES + ("paid", "failed", "canceled")
VERIFY_CLAIM_STALE_SECONDS = 30


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def serialize_timestamp(value):
    return value.isoformat() + "Z" if value is not None else None


def effective_unit_price(price, discount_percent):
    """Return effective unit price in Toman, rounded to nearest Toman (half up)."""
    if type(price) is not int or price < 0:
        raise ValueError("price must be a non-negative integer")
    if type(discount_percent) is not int or not 0 <= discount_percent <= 100:
        raise ValueError("discount_percent must be an integer between 0 and 100")
    return (price * (100 - discount_percent) + 50) // 100


def product_to_dict(product):
    return {
        "id": product.id,
        "name": product.name,
        "description": product.description,
        "price": product.price,
        "discount_percent": product.discount_percent,
        "effective_price": effective_unit_price(
            product.price, product.discount_percent
        ),
        "stock": product.stock,
        "category": product.category,
        "weight_grams": product.weight_grams,
        "image_url": product.image_url,
    }


def get_store_settings():
    settings = db.session.get(StoreSetting, 1)
    if settings is None:
        # Migration seeds id=1; keep read endpoints side-effect free if it is absent.
        return StoreSetting(
            id=1,
            shipping_fee=SHIPPING_FEE,
            min_order_amount=0,
            support_phone="",
        )
    return settings


def product_upload_root():
    raw = os.environ.get("SHOP_UPLOAD_DIR")
    if not raw:
        root = os.path.join(app.instance_path, "uploads")
    elif os.path.isabs(raw):
        root = raw
    else:
        root = os.path.join(app.root_path, raw)
    return os.path.abspath(root)


def product_upload_dir():
    return os.path.join(product_upload_root(), "products")


def upload_max_bytes():
    raw = os.environ.get("SHOP_UPLOAD_MAX_BYTES")
    if not raw:
        return DEFAULT_UPLOAD_MAX_BYTES
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_UPLOAD_MAX_BYTES
    if value <= 0:
        return DEFAULT_UPLOAD_MAX_BYTES
    return min(value, MAX_UPLOAD_MAX_BYTES)


def validate_uploaded_image(file_storage):
    stream = file_storage.stream
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(0)
    limit = upload_max_bytes()
    if size <= 0:
        raise ValueError("فایل تصویر خالی است")
    if size > limit:
        raise ValueError(
            "حجم تصویر بیش از حد مجاز است (حداکثر %d بایت)" % limit
        )
    data = stream.read(limit + 1)
    stream.seek(0)
    if len(data) > limit:
        raise ValueError(
            "حجم تصویر بیش از حد مجاز است (حداکثر %d بایت)" % limit
        )
    try:
        with Image.open(io.BytesIO(data)) as image:
            image_format = image.format
            width, height = image.size
            if image_format not in ALLOWED_IMAGE_FORMATS:
                raise ValueError("فرمت تصویر مجاز نیست؛ فقط JPEG، PNG یا WebP")
            if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                raise ValueError("ابعاد تصویر بیش از حد مجاز است")
            image.verify()
    except ValueError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError):
        raise ValueError("فایل ارسالی تصویر معتبر نیست")
    return data, ALLOWED_IMAGE_FORMATS[image_format]


def save_product_image(data, extension):
    directory = product_upload_dir()
    os.makedirs(directory, exist_ok=True)
    filename = f"{uuid.uuid4().hex}.{extension}"
    target = os.path.join(directory, filename)
    fd, temp_path = tempfile.mkstemp(prefix=".product-upload-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, target)
        try:
            os.chmod(target, 0o644)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    return filename


def admin_authenticated():
    auth = request.authorization
    password = os.environ.get("SHOP_ADMIN_PASSWORD")
    return bool(
        password
        and auth
        and auth.type == "basic"
        and auth.username == "admin"
        and compare_digest(
            (auth.password or "").encode("utf-8"),
            password.encode("utf-8"),
        )
    )


def admin_unauthorized_response():
    return Response(
        "Admin login required",
        status=401,
        headers={"WWW-Authenticate": 'Basic realm="Snack Shop"'},
    )


def get_admin_csrf_token():
    token = session.get("admin_csrf")
    if not isinstance(token, str) or len(token) < 32:
        token = secrets.token_urlsafe(32)
        session["admin_csrf"] = token
    return token


@app.before_request
def protect_admin_mutations():
    if request.path.startswith("/admin") and request.method in (
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
    ):
        if not admin_authenticated():
            return admin_unauthorized_response()
        expected = session.get("admin_csrf")
        supplied = request.form.get("csrf_token", "")
        if (
            not isinstance(expected, str)
            or not supplied
            or not compare_digest(expected, str(supplied))
        ):
            return Response("CSRF validation failed", status=400)


app.jinja_env.globals["admin_csrf_token"] = get_admin_csrf_token


class Product(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text, nullable=True)
    price = db.Column(db.Integer, nullable=False)
    stock = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    low_stock_threshold = db.Column(
        db.Integer,
        nullable=False,
        default=DEFAULT_LOW_STOCK_THRESHOLD,
        server_default=str(DEFAULT_LOW_STOCK_THRESHOLD),
    )
    discount_percent = db.Column(
        db.Integer, nullable=False, default=0, server_default="0"
    )
    is_active = db.Column(
        db.Boolean, nullable=False, default=True, server_default=db.text("1")
    )
    category = db.Column(db.String(50))
    weight_grams = db.Column(db.Integer)
    image_url = db.Column(db.String(500))

class User(db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    phone = db.Column(db.String(11), nullable=False, unique=True, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(
        db.DateTime,
        nullable=False,
        default=utcnow,
    )


class Order(db.Model):
    __tablename__ = "orders"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    status = db.Column(db.String(30), nullable=False, default="pending")
    subtotal = db.Column(db.Integer, nullable=False)
    discount_total = db.Column(db.Integer, nullable=True)
    shipping_fee = db.Column(db.Integer, nullable=True)
    total = db.Column(db.Integer, nullable=True)
    recipient_name = db.Column(db.String(100), nullable=True)
    recipient_phone = db.Column(db.String(30), nullable=True)
    shipping_address = db.Column(db.String(500), nullable=True)
    shipping_status = db.Column(
        db.String(20),
        nullable=False,
        default="unfulfilled",
        server_default="unfulfilled",
    )
    tracking_code = db.Column(db.String(100), nullable=True)
    shipped_at = db.Column(db.DateTime, nullable=True)


class Payment(db.Model):
    __tablename__ = "payments"
    __table_args__ = (
        db.Index(
            "uq_payments_active_order",
            "order_id",
            unique=True,
            sqlite_where=db.text(
                "status IN ('created', 'pending', 'verifying', "
                "'verification_pending', 'request_unknown')"
            ),
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"), nullable=False, index=True)
    amount_rial = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(32), nullable=False, default="created")
    environment = db.Column(db.String(16), nullable=False)
    merchant_id = db.Column(db.String(36), nullable=False)
    authority = db.Column(db.String(64), nullable=True, unique=True)
    ref_id = db.Column(db.BigInteger, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    verified_at = db.Column(db.DateTime, nullable=True)


class OrderItem(db.Model):
    __tablename__ = "order_items"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=False)
    product_name = db.Column(db.String(100), nullable=False)
    quantity = db.Column(db.Integer, nullable=False)
    base_unit_price = db.Column(db.Integer, nullable=True)
    discount_percent = db.Column(
        db.Integer, nullable=False, default=0, server_default="0"
    )
    unit_price = db.Column(db.Integer, nullable=False)
    line_total = db.Column(db.Integer, nullable=True)


class StoreSetting(db.Model):
    __tablename__ = "store_settings"

    id = db.Column(db.Integer, primary_key=True)
    shipping_fee = db.Column(
        db.Integer, nullable=False, default=SHIPPING_FEE, server_default=str(SHIPPING_FEE)
    )
    min_order_amount = db.Column(
        db.Integer, nullable=False, default=0, server_default="0"
    )
    support_phone = db.Column(db.String(30), nullable=True, default="")

@app.get("/api/v1/health")
def health():
    return {"status": "ok"}


def normalize_phone(value):
    if not isinstance(value, str):
        return None
    phone = value.strip().translate(DIGIT_TRANSLATION)
    phone = re.sub(r"[\s\-()]", "", phone)
    if phone.startswith("+98"):
        phone = "0" + phone[3:]
    elif phone.startswith("0098"):
        phone = "0" + phone[4:]
    elif phone.startswith("98") and len(phone) == 12:
        phone = "0" + phone[2:]
    return phone if PHONE_RE.fullmatch(phone) else None


def serialize_user(user):
    return {
        "id": user.id,
        "name": user.name,
        "phone": user.phone,
        "created_at": user.created_at.isoformat() + "Z",
    }


def current_user():
    user_id = session.get("user_id")
    if user_id is None:
        return None
    return db.session.get(User, user_id)


def login_user(user):
    session.clear()
    session["user_id"] = user.id
    session.permanent = True


@app.post("/api/v1/auth/register")
def register():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return {"error": "بدنهٔ درخواست باید JSON باشد"}, 400

    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        return {"error": "نام و نام خانوادگی الزامی است", "field": "name"}, 400
    name = " ".join(name.split())
    if len(name) > 100:
        return {"error": "نام بیش از حد طولانی است", "field": "name"}, 400

    phone = normalize_phone(data.get("phone"))
    if phone is None:
        return {
            "error": "شماره موبایل باید ۱۱ رقم و با ۰۹ شروع شود",
            "field": "phone",
        }, 400

    password = data.get("password")
    if not isinstance(password, str) or len(password) < 8:
        return {
            "error": "رمز عبور باید حداقل ۸ کاراکتر باشد",
            "field": "password",
        }, 400
    if len(password) > 128:
        return {
            "error": "رمز عبور بیش از حد طولانی است",
            "field": "password",
        }, 400

    if db.session.scalar(db.select(User).where(User.phone == phone)) is not None:
        return {"error": "این شماره موبایل قبلاً ثبت شده است", "field": "phone"}, 409

    user = User(
        name=name,
        phone=phone,
        password_hash=generate_password_hash(password),
    )
    db.session.add(user)
    db.session.commit()
    login_user(user)
    return {"user": serialize_user(user)}, 201


@app.post("/api/v1/auth/login")
def login():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return {"error": "بدنهٔ درخواست باید JSON باشد"}, 400

    phone = normalize_phone(data.get("phone"))
    password = data.get("password")
    if phone is None or not isinstance(password, str) or not password:
        return {"error": "شماره موبایل یا رمز عبور اشتباه است"}, 401

    user = db.session.scalar(db.select(User).where(User.phone == phone))
    if user is None or not check_password_hash(user.password_hash, password):
        return {"error": "شماره موبایل یا رمز عبور اشتباه است"}, 401

    login_user(user)
    return {"user": serialize_user(user)}


@app.post("/api/v1/auth/logout")
def logout():
    session.clear()
    return {"ok": True}


@app.get("/api/v1/auth/me")
def me():
    user = current_user()
    if user is None:
        return {"error": "ابتدا وارد حساب کاربری خود شوید"}, 401
    return {"user": serialize_user(user)}


@app.get("/api/v1/products")
def get_products():
    category = request.args.get("category", "").strip()
    query = db.select(Product).where(Product.is_active.is_(True)).order_by(Product.id)

    if category:
        query = query.where(Product.category == category)

    if request.args.get("in_stock") == "1":
        query = query.where(Product.stock > 0)
    rows = db.session.scalars(query).all()

    return {"products": [product_to_dict(row) for row in rows]}


@app.get("/api/v1/products/<int:product_id>")
def get_product(product_id):
    product = db.session.get(Product, product_id)

    if product is None or not product.is_active:
        return {"error": "محصول پیدا نشد"}, 404

    return product_to_dict(product)


@app.get("/api/v1/settings")
def get_public_settings():
    settings = get_store_settings()
    return {
        "shipping_fee": settings.shipping_fee,
        "min_order_amount": settings.min_order_amount,
        "support_phone": settings.support_phone or "",
    }


@app.get("/uploads/products/<path:filename>")
def uploaded_product_image(filename):
    return send_from_directory(product_upload_dir(), filename, max_age=3600)

@app.post("/api/v1/cart/quote")
def quote_cart():
    return calculate_cart(request.get_json(silent=True))


def calculate_cart(data):
    if not isinstance(data, dict):
        return {"error": "بدنهٔ درخواست باید JSON باشد"}, 400

    items = data.get("items")
    if not isinstance(items, list) or not items:
        return {"error": "سبد خرید خالی یا نامعتبر است"}, 400

    quantities = {}
    for item in items:
        if not isinstance(item, dict):
            return {"error": "آیتم سبد خرید نامعتبر است"}, 400

        product_id = item.get("product_id")
        quantity = item.get("quantity")
        if type(product_id) is not int or product_id <= 0:
            return {"error": "شناسهٔ محصول باید عدد صحیح مثبت باشد"}, 400
        if type(quantity) is not int or quantity <= 0:
            return {"error": "تعداد باید عدد صحیح مثبت باشد"}, 400

        quantities[product_id] = quantities.get(product_id, 0) + quantity

    products = db.session.scalars(
        db.select(Product).where(Product.id.in_(quantities))
    ).all()
    products_by_id = {product.id: product for product in products}
    settings = get_store_settings()

    result = []
    subtotal = 0
    discount_total = 0

    for product_id, quantity in quantities.items():
        product = products_by_id.get(product_id)
        if product is None:
            return {"error": "محصول پیدا نشد", "product_id": product_id}, 404
        if not product.is_active:
            return {
                "error": "این محصول غیرفعال است",
                "product_id": product_id,
            }, 409
        if product.stock <= 0:
            return {
                "error": "این محصول ناموجود است",
                "product_id": product_id,
                "available_stock": 0,
            }, 409
        if quantity > product.stock:
            return {
                "error": "موجودی کافی نیست",
                "product_id": product_id,
                "available_stock": product.stock,
            }, 409

        try:
            unit_price = effective_unit_price(
                product.price, product.discount_percent
            )
        except ValueError:
            app.logger.error("product price/discount invalid product_id=%s", product_id)
            return {
                "error": "قیمت یا درصد تخفیف محصول نامعتبر است",
                "product_id": product_id,
            }, 500

        line_total = unit_price * quantity
        line_discount = (product.price - unit_price) * quantity
        subtotal += line_total
        discount_total += line_discount
        result.append({
            "product_id": product.id,
            "name": product.name,
            "quantity": quantity,
            "base_unit_price": product.price,
            "discount_percent": product.discount_percent,
            "unit_price": unit_price,
            "line_total": line_total,
        })

    if subtotal < settings.min_order_amount:
        return {
            "error": "جمع کالاها کمتر از حداقل مبلغ خرید است",
            "min_order_amount": settings.min_order_amount,
            "subtotal": subtotal,
        }, 400

    shipping_fee = int(settings.shipping_fee)
    return {
        "items": result,
        "subtotal": subtotal,
        "discount_total": discount_total,
        "shipping_fee": shipping_fee,
        "min_order_amount": settings.min_order_amount,
        "total": subtotal + shipping_fee,
    }


@app.post("/api/v1/orders")
def create_order():
    user = current_user()
    if user is None:
        return {"error": "ابتدا وارد حساب کاربری خود شوید"}, 401
    user_id = user.id

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return {"error": "بدنهٔ درخواست باید JSON باشد"}, 400

    is_sqlite = db.engine.dialect.name == "sqlite"
    try:
        if is_sqlite:
            # Serialize stock checks and decrements before the first read transaction.
            db.session.rollback()
            db.session.execute(text("BEGIN IMMEDIATE"))

        cart = calculate_cart(data)
        if isinstance(cart, tuple):
            db.session.rollback()
            return cart

        recipient = {}
        for field, max_length in (
            ("recipient_name", 100),
            ("recipient_phone", 30),
            ("shipping_address", 500),
        ):
            value = data.get(field)
            if not isinstance(value, str) or not value.strip():
                db.session.rollback()
                return {"error": "این فیلد الزامی است", "field": field}, 400

            value = value.strip()
            if len(value) > max_length:
                db.session.rollback()
                return {"error": "مقدار این فیلد بیش از حد طولانی است", "field": field}, 400

            recipient[field] = value

        if cart["total"] <= 0:
            db.session.rollback()
            return {
                "error": "سفارش با مبلغ نهایی صفر در این نسخه پشتیبانی نمی‌شود و قابل ثبت نیست"
            }, 400

        # Atomic conditional decrement prevents selling the same last unit twice.
        for item in cart["items"]:
            result = db.session.execute(
                update(Product)
                .where(
                    Product.id == item["product_id"],
                    Product.is_active.is_(True),
                    Product.stock >= item["quantity"],
                )
                .values(stock=Product.stock - item["quantity"])
            )
            if result.rowcount != 1:
                db.session.rollback()
                current = db.session.get(Product, item["product_id"])
                if current is None:
                    return {"error": "محصول پیدا نشد", "product_id": item["product_id"]}, 404
                if not current.is_active:
                    return {
                        "error": "این محصول غیرفعال است",
                        "product_id": item["product_id"],
                    }, 409
                return {
                    "error": "موجودی کافی نیست",
                    "product_id": item["product_id"],
                    "available_stock": max(current.stock, 0),
                }, 409

        order = Order(
            user_id=user_id,
            status="pending",
            shipping_status="unfulfilled",
            subtotal=cart["subtotal"],
            discount_total=cart["discount_total"],
            shipping_fee=cart["shipping_fee"],
            total=cart["total"],
            **recipient,
        )
        db.session.add(order)
        db.session.flush()

        for item in cart["items"]:
            db.session.add(OrderItem(
                order_id=order.id,
                product_id=item["product_id"],
                product_name=item["name"],
                quantity=item["quantity"],
                base_unit_price=item["base_unit_price"],
                discount_percent=item["discount_percent"],
                unit_price=item["unit_price"],
                line_total=item["line_total"],
            ))

        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    return {
        "order_id": order.id,
        "status": order.status,
        "shipping_status": order.shipping_status,
        "subtotal": order.subtotal,
        "discount_total": order.discount_total,
        "shipping_fee": order.shipping_fee,
        "total": order.total,
    }, 201

def payment_to_dict(payment, include_url=True):
    data = {
        "id": payment.id,
        "order_id": payment.order_id,
        "status": payment.status,
        "amount_rial": payment.amount_rial,
        "environment": payment.environment,
        "authority": payment.authority,
        "created_at": serialize_timestamp(payment.created_at),
        "updated_at": serialize_timestamp(payment.updated_at),
    }
    if payment.ref_id is not None:
        data["ref_id"] = payment.ref_id
    if payment.verified_at is not None:
        data["verified_at"] = serialize_timestamp(payment.verified_at)
    if (
        include_url
        and payment.status == "pending"
        and payment.authority
        and payment.environment in ("sandbox", "live")
    ):
        data["payment_url"] = zarinpal.start_pay_url(payment.environment, payment.authority)
    return data


def payment_start_response(payment):
    data = payment_to_dict(payment)
    return {
        "payment_id": data["id"],
        "order_id": data["order_id"],
        "status": data["status"],
        "amount_rial": data["amount_rial"],
        "environment": data["environment"],
        "authority": data["authority"],
        "payment_url": data.get("payment_url"),
    }


def active_payment_for_order(order_id):
    return db.session.scalar(
        db.select(Payment)
        .where(Payment.order_id == order_id, Payment.status.in_(ACTIVE_PAYMENT_STATUSES))
        .order_by(Payment.id.desc())
    )


def active_payment_conflict(payment):
    if payment.status == "pending" and payment.authority:
        return payment_start_response(payment), 200

    if payment.status == "request_unknown":
        message = "وضعیت پرداخت قبلی نامشخص است؛ لطفاً بعداً وضعیت سفارش را بررسی کنید"
    elif payment.status in ("verifying", "verification_pending"):
        message = "پرداخت در حال بررسی است؛ لطفاً بعداً وضعیت سفارش را بررسی کنید"
    else:
        message = "یک پرداخت در حال ایجاد است؛ لطفاً کمی بعد دوباره تلاش کنید"

    return {
        "error": message,
        "payment_id": payment.id,
        "status": payment.status,
    }, 409


def mark_payment_status(payment_id, from_status, to_status):
    result = db.session.execute(
        update(Payment)
        .where(Payment.id == payment_id, Payment.status == from_status)
        .values(status=to_status, updated_at=utcnow())
    )
    db.session.commit()
    return result.rowcount == 1


def finalize_payment_success(payment_id, ref_id):
    """Mark payment paid and order paid in one transaction, exactly once."""
    now = utcnow()
    values = {
        "status": "paid",
        "verified_at": now,
        "updated_at": now,
    }
    if ref_id is not None:
        values["ref_id"] = ref_id

    result = db.session.execute(
        update(Payment)
        .where(Payment.id == payment_id, Payment.status == "verifying")
        .values(**values)
    )
    finalized = result.rowcount == 1
    if finalized:
        order_id = db.session.scalar(
            db.select(Payment.order_id).where(Payment.id == payment_id)
        )
        if order_id is not None:
            db.session.execute(
                update(Order)
                .where(Order.id == order_id, Order.status != "paid")
                .values(status="paid")
            )
        db.session.commit()
    else:
        db.session.commit()
    return finalized


@app.post("/api/v1/payments")
def start_payment():
    user = current_user()
    if user is None:
        return {"error": "ابتدا وارد حساب کاربری خود شوید"}, 401

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return {"error": "بدنهٔ درخواست باید JSON باشد"}, 400

    order_id = data.get("order_id")
    if type(order_id) is not int or order_id <= 0:
        return {
            "error": "شناسهٔ سفارش باید عدد صحیح مثبت باشد",
            "field": "order_id",
        }, 400

    order = db.session.get(Order, order_id)
    if order is None:
        return {"error": "سفارش پیدا نشد"}, 404
    if order.user_id != user.id:
        return {"error": "دسترسی به این سفارش مجاز نیست"}, 403

    if order.status == "paid":
        return {"error": "این سفارش قبلاً پرداخت شده است"}, 409
    if order.status != "pending":
        return {"error": "وضعیت سفارش اجازهٔ پرداخت نمی‌دهد"}, 409

    if type(order.total) is not int or order.total <= 0:
        return {"error": "مبلغ سفارش نامعتبر است"}, 400

    amount_rial = order.total * RIAL_PER_TOMAN
    if amount_rial < MIN_PAYMENT_RIAL or amount_rial > MAX_PAYMENT_RIAL:
        return {
            "error": "مبلغ سفارش برای پرداخت آنلاین در محدودهٔ مجاز درگاه نیست"
        }, 400

    has_paid_payment = db.session.scalar(
        db.select(Payment.id).where(
            Payment.order_id == order.id, Payment.status == "paid"
        )
    )
    if has_paid_payment is not None:
        return {"error": "این سفارش قبلاً پرداخت شده است"}, 409

    active = active_payment_for_order(order.id)
    if active is not None:
        return active_payment_conflict(active)

    try:
        config = zarinpal.load_config()
    except zarinpal.ZarinpalConfigError as exc:
        app.logger.error("payment config error: %s", exc)
        return {"error": "تنظیمات درگاه پرداخت نامعتبر است"}, 503

    payment = Payment(
        order_id=order.id,
        amount_rial=amount_rial,
        status="created",
        environment=config.mode,
        merchant_id=config.merchant_id,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.session.add(payment)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        active = active_payment_for_order(order.id)
        if active is not None:
            return active_payment_conflict(active)
        return {"error": "ثبت پرداخت ناموفق بود؛ لطفاً دوباره تلاش کنید"}, 409

    payment_id = payment.id

    try:
        result = zarinpal.request_payment(
            config,
            amount_rial=amount_rial,
            description=f"پرداخت سفارش شماره {order.id}",
            order_id=order.id,
        )
    except zarinpal.GatewayTemporaryError as exc:
        mark_payment_status(payment_id, "created", "request_unknown")
        app.logger.warning(
            "payment request uncertain payment_id=%s order_id=%s mode=%s reason=%s",
            payment_id, order.id, config.mode, exc.reason,
        )
        return {
            "error": "وضعیت پرداخت نامشخص است؛ لطفاً بعداً وضعیت سفارش را بررسی کنید",
            "payment_id": payment_id,
            "status": "request_unknown",
        }, 504
    except zarinpal.GatewayRejected as exc:
        mark_payment_status(payment_id, "created", "failed")
        app.logger.warning(
            "payment request rejected payment_id=%s order_id=%s mode=%s code=%s",
            payment_id, order.id, config.mode, exc.code,
        )
        return {"error": "درخواست پرداخت توسط درگاه رد شد"}, 502
    except Exception:
        mark_payment_status(payment_id, "created", "request_unknown")
        app.logger.exception(
            "payment request unexpected error payment_id=%s order_id=%s",
            payment_id, order.id,
        )
        return {
            "error": "وضعیت پرداخت نامشخص است؛ لطفاً بعداً وضعیت سفارش را بررسی کنید",
            "payment_id": payment_id,
            "status": "request_unknown",
        }, 504

    authority = result.get("authority")
    if not isinstance(authority, str) or not authority:
        mark_payment_status(payment_id, "created", "request_unknown")
        app.logger.error(
            "payment request returned no authority payment_id=%s order_id=%s",
            payment_id, order.id,
        )
        return {
            "error": "پاسخ درگاه نامعتبر بود؛ لطفاً بعداً وضعیت سفارش را بررسی کنید",
            "payment_id": payment_id,
            "status": "request_unknown",
        }, 504

    try:
        result = db.session.execute(
            update(Payment)
            .where(Payment.id == payment_id, Payment.status == "created")
            .values(status="pending", authority=authority, updated_at=utcnow())
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        mark_payment_status(payment_id, "created", "request_unknown")
        app.logger.error(
            "payment authority conflict payment_id=%s order_id=%s",
            payment_id, order.id,
        )
        return {
            "error": "وضعیت پرداخت نامشخص است؛ لطفاً بعداً وضعیت سفارش را بررسی کنید",
            "payment_id": payment_id,
            "status": "request_unknown",
        }, 504

    if result.rowcount != 1:
        db.session.rollback()
        current = db.session.get(Payment, payment_id)
        if current is not None and current.status == "pending" and current.authority:
            return payment_start_response(current), 200
        return {"error": "وضعیت پرداخت تغییر کرد؛ لطفاً دوباره تلاش کنید"}, 409

    payment = db.session.get(Payment, payment_id)
    app.logger.info(
        "payment initiated payment_id=%s order_id=%s mode=%s",
        payment_id, order.id, payment.environment,
    )
    return payment_start_response(payment), 201


@app.get("/api/v1/payments/zarinpal/callback")
def zarinpal_callback():
    authority = request.args.get("Authority", "").strip()
    browser_status = request.args.get("Status", "").strip()

    if not authority or len(authority) > 64:
        return {"error": "پرداخت پیدا نشد"}, 404

    payment = db.session.scalar(
        db.select(Payment).where(Payment.authority == authority)
    )
    if payment is None:
        app.logger.warning("payment callback with unknown authority")
        return {"error": "پرداخت پیدا نشد"}, 404

    payment_id = payment.id

    if payment.status == "paid":
        return {"status": "paid"}

    # Browser Status is not proof of payment. NOK only marks a pending attempt
    # as canceled; a later server-side verify is still required to mark paid.
    if browser_status != "OK":
        db.session.execute(
            update(Payment)
            .where(
                Payment.id == payment_id,
                Payment.status.in_(("pending", "verification_pending")),
            )
            .values(status="canceled", updated_at=utcnow())
        )
        db.session.commit()
        current = db.session.get(Payment, payment_id)
        if current.status == "paid":
            return {"status": "paid"}
        if current.status == "failed":
            return {"status": "failed"}
        if current.status == "canceled":
            app.logger.info(
                "payment canceled via callback payment_id=%s order_id=%s",
                payment_id, current.order_id,
            )
            return {"status": "canceled"}
        return {"status": "processing"}

    now = utcnow()
    stale_before = now - timedelta(seconds=VERIFY_CLAIM_STALE_SECONDS)
    claim = db.session.execute(
        update(Payment)
        .where(
            Payment.id == payment_id,
            or_(
                Payment.status.in_(("pending", "verification_pending", "canceled")),
                and_(Payment.status == "verifying", Payment.updated_at <= stale_before),
            ),
        )
        .values(status="verifying", updated_at=now)
    )
    db.session.commit()

    if claim.rowcount != 1:
        current = db.session.get(Payment, payment_id)
        if current.status == "paid":
            return {"status": "paid"}
        if current.status == "failed":
            return {"status": "failed"}
        app.logger.info(
            "payment verify already in progress payment_id=%s order_id=%s status=%s",
            payment_id, current.order_id, current.status,
        )
        return {"status": "processing"}, 202

    payment = db.session.get(Payment, payment_id)
    try:
        timeout = zarinpal.get_timeout()
    except zarinpal.ZarinpalConfigError:
        timeout = zarinpal.DEFAULT_TIMEOUT_SECONDS

    try:
        result = zarinpal.verify_payment(
            payment.environment,
            payment.merchant_id,
            payment.amount_rial,
            payment.authority,
            timeout=timeout,
        )
    except zarinpal.GatewayTemporaryError as exc:
        mark_payment_status(payment_id, "verifying", "verification_pending")
        app.logger.warning(
            "payment verify temporary error payment_id=%s order_id=%s mode=%s reason=%s code=%s",
            payment_id, payment.order_id, payment.environment, exc.reason, exc.code,
        )
        return {"status": "pending"}, 503
    except zarinpal.GatewayRejected as exc:
        mark_payment_status(payment_id, "verifying", "failed")
        app.logger.warning(
            "payment verify rejected payment_id=%s order_id=%s mode=%s code=%s",
            payment_id, payment.order_id, payment.environment, exc.code,
        )
        return {"status": "failed"}
    except Exception:
        mark_payment_status(payment_id, "verifying", "verification_pending")
        app.logger.exception(
            "payment verify unexpected error payment_id=%s order_id=%s",
            payment_id, payment.order_id,
        )
        return {"status": "pending"}, 503

    try:
        finalized = finalize_payment_success(payment_id, result.get("ref_id"))
    except Exception:
        db.session.rollback()
        try:
            mark_payment_status(payment_id, "verifying", "verification_pending")
        except Exception:
            db.session.rollback()
        app.logger.exception(
            "payment finalize failed after verify payment_id=%s order_id=%s",
            payment_id, payment.order_id,
        )
        return {"status": "pending"}, 503

    app.logger.info(
        "payment verify success payment_id=%s order_id=%s mode=%s gateway_code=%s finalized=%s",
        payment_id, payment.order_id, payment.environment, result.get("code"), finalized,
    )
    return {"status": "paid"}


@app.get("/api/v1/orders/<int:order_id>/payment")
def get_order_payment(order_id):
    user = current_user()
    if user is None:
        return {"error": "ابتدا وارد حساب کاربری خود شوید"}, 401

    order = db.session.get(Order, order_id)
    if order is None:
        return {"error": "سفارش پیدا نشد"}, 404
    if order.user_id != user.id:
        return {"error": "دسترسی به این سفارش مجاز نیست"}, 403

    payment = db.session.scalar(
        db.select(Payment)
        .where(Payment.order_id == order.id)
        .order_by(Payment.id.desc())
    )
    return {
        "order_id": order.id,
        "order_status": order.status,
        "payment": payment_to_dict(payment) if payment is not None else None,
    }



class AdminCSRFForm(BaseForm):
    csrf_token = HiddenField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.csrf_token.data = get_admin_csrf_token()

    def validate_csrf_token(self, field):
        expected = session.get("admin_csrf")
        if (
            not isinstance(expected, str)
            or not field.data
            or not compare_digest(expected, str(field.data))
        ):
            raise ValidationError("نشست فرم نامعتبر است؛ صفحه را دوباره باز کنید")

    def populate_obj(self, obj):
        for name, field in self._fields.items():
            if name == "csrf_token":
                continue
            field.populate_obj(obj, name)


class ProductImageUploadField(FileField):
    def __init__(self, label=None, **kwargs):
        super().__init__(label, **kwargs)
        self.saved_filename = None
        self._validated_data = None
        self._extension = None

    def process_formdata(self, valuelist):
        self.data = None
        if valuelist:
            candidate = valuelist[0]
            if isinstance(candidate, FileStorage) and candidate.filename:
                self.data = candidate

    def _value(self):
        return ""

    def pre_validate(self, form):
        if self.data is None:
            self._validated_data = None
            self._extension = None
            return
        try:
            data, extension = validate_uploaded_image(self.data)
        except ValueError as exc:
            raise ValidationError(str(exc))
        self._validated_data = data
        self._extension = extension

    def populate_obj(self, obj, name):
        if self.data is None:
            return
        data = self._validated_data
        extension = self._extension
        if data is None or extension is None:
            data, extension = validate_uploaded_image(self.data)
        filename = save_product_image(data, extension)
        self.saved_filename = filename
        setattr(obj, "image_url", url_for("uploaded_product_image", filename=filename))


class ProductAdminForm(AdminCSRFForm):
    name = StringField(
        "نام محصول",
        validators=[InputRequired(message="نام محصول الزامی است"), Length(max=100)],
    )
    description = TextAreaField(
        "توضیحات", validators=[Optional(), Length(max=5000)]
    )
    price = IntegerField(
        "قیمت پایه (تومان)",
        validators=[
            InputRequired(message="قیمت الزامی است"),
            NumberRange(min=0, max=MAX_PRICE_TOMAN, message="قیمت باید عدد صحیح نامنفی باشد"),
        ],
    )
    discount_percent = IntegerField(
        "درصد تخفیف (۰ تا ۱۰۰)",
        default=0,
        validators=[
            InputRequired(message="درصد تخفیف الزامی است"),
            NumberRange(min=0, max=100, message="درصد تخفیف باید عدد صحیح بین ۰ تا ۱۰۰ باشد"),
        ],
    )
    stock = IntegerField(
        "موجودی",
        default=0,
        validators=[
            InputRequired(message="موجودی الزامی است"),
            NumberRange(min=0, max=MAX_STOCK, message="موجودی باید عدد صحیح نامنفی باشد"),
        ],
    )
    low_stock_threshold = IntegerField(
        "آستانهٔ کم‌موجودی",
        default=DEFAULT_LOW_STOCK_THRESHOLD,
        validators=[
            InputRequired(message="آستانهٔ کم‌موجودی الزامی است"),
            NumberRange(min=0, max=MAX_STOCK, message="آستانه باید عدد صحیح نامنفی باشد"),
        ],
    )
    category = StringField("دسته‌بندی", validators=[Optional(), Length(max=50)])
    weight_grams = IntegerField(
        "وزن (گرم)",
        validators=[
            Optional(),
            NumberRange(min=0, max=10_000_000, message="وزن باید عدد صحیح نامنفی باشد"),
        ],
    )
    is_active = BooleanField("فعال", default=True)
    image_url = StringField(
        "لینک تصویر (اختیاری / حفظ لینک قدیمی)",
        validators=[Optional(), Length(max=500)],
    )
    image_upload = ProductImageUploadField(
        "آپلود تصویر (JPEG، PNG یا WebP؛ حداکثر حجم در تنظیمات سرور)"
    )

    def validate_name(self, field):
        if not field.data or not field.data.strip():
            raise ValidationError("نام محصول الزامی است")

    def validate_discount_percent(self, field):
        if field.data is None or type(field.data) is not int or not 0 <= field.data <= 100:
            raise ValidationError("درصد تخفیف باید عدد صحیح بین ۰ تا ۱۰۰ باشد")


class StoreSettingsForm(AdminCSRFForm):
    shipping_fee = IntegerField(
        "هزینهٔ ثابت ارسال (تومان)",
        validators=[
            InputRequired(message="هزینهٔ ارسال الزامی است"),
            NumberRange(min=0, max=MAX_PRICE_TOMAN, message="هزینهٔ ارسال باید عدد صحیح نامنفی باشد"),
        ],
    )
    min_order_amount = IntegerField(
        "حداقل مبلغ خرید کالاها (تومان)",
        validators=[
            InputRequired(message="حداقل مبلغ خرید الزامی است"),
            NumberRange(min=0, max=MAX_PRICE_TOMAN, message="حداقل خرید باید عدد صحیح نامنفی باشد"),
        ],
    )
    support_phone = StringField(
        "شمارهٔ پشتیبانی", validators=[Optional(), Length(max=30)]
    )


class LowStockFilter(BaseSQLAFilter):
    def apply(self, query, value, alias=None):
        return query.filter(Product.stock > 0, Product.stock <= Product.low_stock_threshold)

    def operation(self):
        return "کم‌موجود"


class OutOfStockFilter(BaseSQLAFilter):
    def apply(self, query, value, alias=None):
        return query.filter(Product.stock == 0)

    def operation(self):
        return "ناموجود"


class PaidUnshippedFilter(BaseSQLAFilter):
    def apply(self, query, value, alias=None):
        return query.filter(Order.status == "paid", Order.shipping_status != "shipped")

    def operation(self):
        return "پرداخت‌شده ولی ارسال‌نشده"


class PaymentNeedsReviewFilter(BaseSQLAFilter):
    def apply(self, query, value, alias=None):
        return query.filter(
            Payment.status.in_(
                ("created", "verifying", "verification_pending", "request_unknown")
            )
        )

    def operation(self):
        return "نیازمند بررسی"


def format_admin_price(view, context, model, name):
    base = model.price
    try:
        effective = effective_unit_price(model.price, model.discount_percent)
    except ValueError:
        effective = base
    return f"{base:,} / مؤثر: {effective:,}"


def format_admin_product_image(view, context, model, name):
    if not model.image_url:
        return ""
    return Markup('<img src="%s" alt="" style="max-height:48px;max-width:72px;">') % escape(model.image_url)


def format_admin_amount_rial(view, context, model, name):
    return f"{model.amount_rial:,} ریال"


def format_admin_order_link(view, context, model, name):
    return Markup('<a href="%s">%s</a>') % (
        escape(url_for("order.details_view", id=model.order_id)),
        model.order_id,
    )


def format_order_id_link(view, context, model, name):
    return Markup('<a href="%s">%s</a>') % (
        escape(url_for("order.details_view", id=model.id)),
        model.id,
    )


def format_admin_toman(view, context, model, name):
    value = getattr(model, name)
    return "" if value is None else f"{value:,} تومان"


class AdminAccess:
    def is_accessible(self):
        return admin_authenticated()

    def inaccessible_callback(self, name, **kwargs):
        return admin_unauthorized_response()


class ShopAdminIndex(AdminAccess, AdminIndexView):
    pass


class ProductAdmin(AdminAccess, ModelView):
    form = ProductAdminForm
    column_list = (
        "id",
        "image_url",
        "name",
        "price",
        "discount_percent",
        "stock",
        "low_stock_threshold",
        "category",
        "weight_grams",
        "is_active",
    )
    column_labels = {
        "id": "شناسه",
        "image_url": "تصویر",
        "name": "نام",
        "price": "قیمت پایه / مؤثر (تومان)",
        "discount_percent": "تخفیف (٪)",
        "stock": "موجودی",
        "low_stock_threshold": "آستانهٔ کم‌موجودی",
        "category": "دسته‌بندی",
        "weight_grams": "وزن (گرم)",
        "is_active": "فعال",
    }
    column_formatters = {
        "image_url": format_admin_product_image,
        "price": format_admin_price,
    }
    column_filters = [
        LowStockFilter(Product.stock, "کم‌موجود"),
        OutOfStockFilter(Product.stock, "ناموجود"),
        FilterEqual(Product.category, "دسته‌بندی"),
        BooleanEqualFilter(Product.is_active, "فعال"),
        FilterEqual(Product.stock, "موجودی"),
    ]
    column_searchable_list = ("name", "category", "description")
    column_default_sort = ("id", True)
    can_delete = False

    def _discard_failed_upload(self, form):
        field = getattr(form, "image_upload", None)
        filename = getattr(field, "saved_filename", None)
        if filename:
            try:
                os.unlink(os.path.join(product_upload_dir(), filename))
            except OSError:
                pass

    def create_model(self, form):
        result = super().create_model(form)
        if not result:
            self._discard_failed_upload(form)
        return result

    def update_model(self, form, model):
        result = super().update_model(form, model)
        if not result:
            self._discard_failed_upload(form)
        return result

    def on_model_change(self, form, model, is_created):
        model.name = " ".join(model.name.split())
        if model.category is not None:
            model.category = model.category.strip() or None
        if model.description is not None:
            model.description = model.description.strip() or None
        if model.image_url is not None:
            model.image_url = model.image_url.strip() or None
        if model.discount_percent is None:
            model.discount_percent = 0
        if model.low_stock_threshold is None:
            model.low_stock_threshold = DEFAULT_LOW_STOCK_THRESHOLD
        if model.is_active is None:
            model.is_active = True
        if model.stock is None:
            model.stock = 0


class OrderAdmin(AdminAccess, ModelView):
    column_list = (
        "id",
        "user_id",
        "status",
        "shipping_status",
        "tracking_code",
        "shipped_at",
        "subtotal",
        "discount_total",
        "shipping_fee",
        "total",
        "recipient_name",
        "recipient_phone",
    )
    column_labels = {
        "id": "شماره سفارش",
        "user_id": "شناسه کاربر",
        "status": "وضعیت پرداخت",
        "shipping_status": "وضعیت ارسال",
        "tracking_code": "کد رهگیری",
        "shipped_at": "زمان ارسال",
        "subtotal": "جمع کالاها (تومان)",
        "discount_total": "تخفیف (تومان)",
        "shipping_fee": "هزینه ارسال (تومان)",
        "total": "مبلغ نهایی (تومان)",
        "recipient_name": "نام گیرنده",
        "recipient_phone": "تلفن گیرنده",
    }
    column_formatters = {
        "id": format_order_id_link,
        "subtotal": format_admin_toman,
        "discount_total": format_admin_toman,
        "shipping_fee": format_admin_toman,
        "total": format_admin_toman,
    }
    column_filters = [
        PaidUnshippedFilter(Order.status, "پرداخت‌شده ولی ارسال‌نشده"),
        FilterEqual(Order.status, "وضعیت پرداخت"),
        FilterEqual(Order.shipping_status, "وضعیت ارسال"),
        FilterEqual(Order.id, "شماره سفارش"),
        FilterEqual(Order.tracking_code, "کد رهگیری"),
        FilterEqual(Order.recipient_phone, "تلفن گیرنده"),
    ]
    column_searchable_list = (
        "id",
        "tracking_code",
        "recipient_phone",
        "recipient_name",
        "user_id",
    )
    column_default_sort = ("id", True)
    can_create = False
    can_edit = False
    can_delete = False
    can_view_details = False

    @expose("/details/<int:id>")
    def details_view(self, id):
        order = db.session.get(Order, id)
        if order is None:
            abort(404)
        items = db.session.scalars(
            db.select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.id)
        ).all()
        payments = db.session.scalars(
            db.select(Payment).where(Payment.order_id == order.id).order_by(Payment.id.desc())
        ).all()
        return self.render(
            "admin/order_details.html",
            order=order,
            items=items,
            payments=payments,
        )

    @expose("/shipping/<int:order_id>", methods=("POST",))
    def shipping_action(self, order_id):
        order = db.session.get(Order, order_id)
        if order is None:
            abort(404)
        action = (request.form.get("action") or "").strip()
        if action == "processing":
            result = db.session.execute(
                update(Order)
                .where(
                    Order.id == order_id,
                    Order.status == "paid",
                    Order.shipping_status == "unfulfilled",
                )
                .values(shipping_status="processing")
            )
            db.session.commit()
            if result.rowcount == 1:
                flash("سفارش در حال آماده‌سازی شد", "success")
            else:
                flash("انتقال وضعیت ارسال نامعتبر است", "error")
        elif action == "shipped":
            tracking_code = (request.form.get("tracking_code") or "").strip()
            if not tracking_code or len(tracking_code) > 100:
                flash("برای ثبت ارسال، کد رهگیری الزامی است (حداکثر ۱۰۰ کاراکتر)", "error")
                return redirect(url_for("order.details_view", id=order_id))
            result = db.session.execute(
                update(Order)
                .where(
                    Order.id == order_id,
                    Order.status == "paid",
                    Order.shipping_status == "processing",
                    Order.tracking_code.is_(None),
                )
                .values(
                    shipping_status="shipped",
                    tracking_code=tracking_code,
                    shipped_at=utcnow(),
                )
            )
            db.session.commit()
            if result.rowcount == 1:
                flash("ارسال سفارش ثبت شد", "success")
            else:
                flash("انتقال وضعیت ارسال نامعتبر است", "error")
        else:
            flash("عملیات ارسال نامعتبر است", "error")
        return redirect(url_for("order.details_view", id=order_id))


class PaymentAdmin(AdminAccess, ModelView):
    column_list = (
        "id",
        "order_id",
        "amount_rial",
        "status",
        "environment",
        "authority",
        "ref_id",
        "created_at",
        "updated_at",
        "verified_at",
    )
    column_labels = {
        "id": "شناسه پرداخت",
        "order_id": "سفارش مرتبط",
        "amount_rial": "مبلغ (ریال)",
        "status": "وضعیت",
        "environment": "محیط",
        "authority": "Authority",
        "ref_id": "کد مرجع",
        "created_at": "زمان ایجاد",
        "updated_at": "آخرین تغییر",
        "verified_at": "زمان تأیید",
    }
    column_formatters = {
        "order_id": format_admin_order_link,
        "amount_rial": format_admin_amount_rial,
    }
    column_filters = [
        PaymentNeedsReviewFilter(Payment.status, "نیازمند بررسی"),
        FilterEqual(Payment.status, "وضعیت"),
        FilterEqual(Payment.environment, "محیط"),
        FilterEqual(Payment.order_id, "شماره سفارش"),
    ]
    column_searchable_list = ("authority", "ref_id", "order_id")
    column_default_sort = ("id", True)
    can_create = False
    can_edit = False
    can_delete = False
    can_view_details = False


class OrderItemAdmin(AdminAccess, ModelView):
    column_list = (
        "id",
        "order_id",
        "product_id",
        "product_name",
        "quantity",
        "base_unit_price",
        "discount_percent",
        "unit_price",
        "line_total",
    )
    column_labels = {
        "id": "شناسه",
        "order_id": "سفارش",
        "product_id": "محصول",
        "product_name": "نام محصول",
        "quantity": "تعداد",
        "base_unit_price": "قیمت پایه واحد (تومان)",
        "discount_percent": "تخفیف (٪)",
        "unit_price": "قیمت مؤثر واحد (تومان)",
        "line_total": "جمع ردیف (تومان)",
    }
    column_default_sort = ("id", True)
    can_create = False
    can_edit = False
    can_delete = False


class StoreSettingsAdmin(AdminAccess, ModelView):
    form = StoreSettingsForm
    column_list = ("shipping_fee", "min_order_amount", "support_phone")
    column_labels = {
        "shipping_fee": "هزینهٔ ثابت ارسال (تومان)",
        "min_order_amount": "حداقل مبلغ خرید کالاها (تومان)",
        "support_phone": "شمارهٔ پشتیبانی",
    }
    can_create = False
    can_delete = False
    can_view_details = False

    def get_query(self):
        return super().get_query().filter(StoreSetting.id == 1)

    def get_count_query(self):
        return super().get_count_query().filter(StoreSetting.id == 1)

    def on_model_change(self, form, model, is_created):
        if model.support_phone is not None:
            model.support_phone = model.support_phone.strip()


class UserAdmin(AdminAccess, ModelView):
    column_list = ("id", "name", "phone", "created_at")
    can_create = False
    can_edit = False
    can_delete = False


admin = Admin(app, name="Snack Shop", index_view=ShopAdminIndex())
admin.add_view(ProductAdmin(Product, db, name="Products"))
admin.add_view(OrderAdmin(Order, db, name="Orders"))
admin.add_view(OrderItemAdmin(OrderItem, db, name="Order Items"))
admin.add_view(PaymentAdmin(Payment, db, name="Payments"))
admin.add_view(StoreSettingsAdmin(StoreSetting, db, name="Store Settings", endpoint="store_settings"))
admin.add_view(UserAdmin(User, db, name="Users"))
