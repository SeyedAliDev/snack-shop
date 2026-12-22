from flask import Flask, Response, request, session
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from datetime import datetime, timedelta, timezone
import os
import re
from hmac import compare_digest
from werkzeug.security import check_password_hash, generate_password_hash

from flask_admin import Admin, AdminIndexView
from flask_admin.contrib.sqla import ModelView

app = Flask(__name__)
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///shop.db"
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

class Product(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    price = db.Column(db.Integer, nullable=False)
    stock = db.Column(db.Integer, nullable=False, server_default="0")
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
        default=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
    )


class Order(db.Model):
    __tablename__ = "orders"

    id = db.Column(db.Integer, primary_key=True)
    status = db.Column(db.String(30), nullable=False, default="pending")
    subtotal = db.Column(db.Integer, nullable=False)
    shipping_fee = db.Column(db.Integer, nullable=True)
    total = db.Column(db.Integer, nullable=True)
    recipient_name = db.Column(db.String(100), nullable=True)
    recipient_phone = db.Column(db.String(30), nullable=True)
    shipping_address = db.Column(db.String(500), nullable=True)


class OrderItem(db.Model):
    __tablename__ = "order_items"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=False)
    product_name = db.Column(db.String(100), nullable=False)
    quantity = db.Column(db.Integer, nullable=False)
    unit_price = db.Column(db.Integer, nullable=False)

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
    query = db.select(Product).order_by(Product.id)

    if category:
        query = query.where(Product.category == category)

    if request.args.get("in_stock") == "1":
        query = query.where(Product.stock > 0)
    rows = db.session.scalars(query).all()

    products = []
    for row in rows:
        products.append({
            "id": row.id,
            "name": row.name,
            "price": row.price,
            "stock": row.stock,
            "category": row.category,
            "weight_grams": row.weight_grams,
            "image_url": row.image_url,
        })

    return {"products": products}

@app.get("/api/v1/products/<int:product_id>")
def get_product(product_id):
    product = db.session.get(Product, product_id)

    if product is None:
        return {"error": "محصول پیدا نشد"}, 404

    return {
        "id": product.id,
        "name": product.name,
        "price": product.price,
        "stock": product.stock,
        "category": product.category,
        "weight_grams": product.weight_grams,
        "image_url": product.image_url,
    }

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

    result = []
    subtotal = 0

    for product_id, quantity in quantities.items():
        product = products_by_id.get(product_id)
        if product is None:
            return {"error": "محصول پیدا نشد", "product_id": product_id}, 404
        if quantity > product.stock:
            return {
                "error": "موجودی کافی نیست",
                "product_id": product_id,
                "available_stock": product.stock,
            }, 409

        line_total = product.price * quantity
        subtotal += line_total
        result.append({
            "product_id": product.id,
            "name": product.name,
            "quantity": quantity,
            "unit_price": product.price,
            "line_total": line_total,
        })

    return {
        "items": result,
        "subtotal": subtotal,
        "shipping_fee": SHIPPING_FEE,
        "total": subtotal + SHIPPING_FEE,
    }

@app.post("/api/v1/orders")
def create_order():
    data = request.get_json(silent=True)
    cart = calculate_cart(data)
    if isinstance(cart, tuple):
        return cart

    recipient = {}
    for field, max_length in (
        ("recipient_name", 100),
        ("recipient_phone", 30),
        ("shipping_address", 500),
    ):
        value = data.get(field)
        if not isinstance(value, str) or not value.strip():
            return {"error": "این فیلد الزامی است", "field": field}, 400

        value = value.strip()
        if len(value) > max_length:
            return {"error": "مقدار این فیلد بیش از حد طولانی است", "field": field}, 400

        recipient[field] = value

    order = Order(
        status="pending",
        subtotal=cart["subtotal"],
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
            unit_price=item["unit_price"],
        ))

    db.session.commit()

    return {
        "order_id": order.id,
        "status": order.status,
        "subtotal": order.subtotal,
        "shipping_fee": order.shipping_fee,
        "total": order.total,
    }, 201

class AdminAccess:
    def is_accessible(self):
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

    def inaccessible_callback(self, name, **kwargs):
        return Response(
            "Admin login required",
            status=401,
            headers={"WWW-Authenticate": 'Basic realm="Snack Shop"'},
        )


class ShopAdminIndex(AdminAccess, AdminIndexView):
    pass


class ProductAdmin(AdminAccess, ModelView):
    column_list = ("name", "price", "stock", "category", "weight_grams")
    can_delete = False

class OrderAdmin(AdminAccess, ModelView):
    column_list = (
        "id",
        "status",
        "subtotal",
        "shipping_fee",
        "total",
        "recipient_name",
        "recipient_phone",
        "shipping_address",
    )
    can_create = False
    can_edit = False
    can_delete = False


class OrderItemAdmin(OrderAdmin):
    column_list = ("order_id", "product_id", "product_name", "quantity", "unit_price")

class UserAdmin(AdminAccess, ModelView):
    column_list = ("id", "name", "phone", "created_at")
    can_create = False
    can_edit = False
    can_delete = False


admin = Admin(app, name="Snack Shop", index_view=ShopAdminIndex())
admin.add_view(ProductAdmin(Product, db, name="Products"))
admin.add_view(OrderAdmin(Order, db, name="Orders"))
admin.add_view(OrderItemAdmin(OrderItem, db, name="Order Items"))
admin.add_view(UserAdmin(User, db, name="Users"))