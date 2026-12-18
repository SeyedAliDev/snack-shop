# Snack Shop — بک‌اند فروشگاه

Single-database configuration for Flask.

## اجرای محلی بک‌اند و پنل مدیریت

دستورهای زیر را در ترمینال اجرا کنید:

```bash
cd ~/Desktop/snack-shop
read -rsp 'رمز پنل: ' SHOP_ADMIN_PASSWORD
printf '\n'
SHOP_ADMIN_PASSWORD="$SHOP_ADMIN_PASSWORD" \
SHOP_SECRET_KEY="$(./.venv312/bin/python -c 'import secrets; print(secrets.token_hex(32))')" \
./.venv312/bin/python -m flask --app app:app run --host 127.0.0.1
```

- `SHOP_ADMIN_PASSWORD`: رمز ورود پنل؛ هنگام اجرا در ترمینال وارد می‌شود.
- `SHOP_SECRET_KEY`: کلید نشست Flask؛ دستور بالا آن را در هر بار اجرا می‌سازد.
- آدرس پنل مدیریت: `http://127.0.0.1:5000/admin/`
- آدرس پایهٔ API: `http://127.0.0.1:5000`

این آدرس‌ها فقط روی دستگاهی کار می‌کنند که Flask روی آن اجرا شده است.

## API نسخهٔ اول

### محصولات

| متد | مسیر | کاربرد |
| --- | --- | --- |
| `GET` | `/api/v1/products` | دریافت لیست محصولات |
| `GET` | `/api/v1/products/1` | دریافت جزئیات محصول شمارهٔ ۱ |

برای دریافت محصول دیگر، به‌جای `1` شناسهٔ همان محصول را بگذارید.

### محاسبهٔ سبد خرید

`POST /api/v1/cart/quote`

هدر درخواست: `Content-Type: application/json`

نمونهٔ بدنهٔ درخواست:

```json
{
  "items": [
    {"product_id": 1, "quantity": 2}
  ]
}
```

نمونهٔ پاسخ:

```json
{
  "items": [
    {
      "product_id": 1,
      "name": "چیپس نمکی",
      "quantity": 2,
      "unit_price": 25000,
      "line_total": 50000
    }
  ],
  "subtotal": 50000,
  "shipping_fee": 30000,
  "total": 80000
}
```

- `subtotal`: جمع قیمت کالاها، بدون هزینهٔ ارسال.
- `shipping_fee`: هزینهٔ ثابت ارسال برای کل سفارش.
- `total`: جمع قیمت کالاها و هزینهٔ ارسال.

این مسیر فقط مبلغ را محاسبه می‌کند و سفارش نمی‌سازد.

### ثبت سفارش

`POST /api/v1/orders`

هدر درخواست: `Content-Type: application/json`

نمونهٔ بدنهٔ درخواست:

```json
{
  "items": [
    {"product_id": 1, "quantity": 2}
  ],
  "recipient_name": "مشتری آزمایشی",
  "recipient_phone": "09000000000",
  "shipping_address": "آدرس آزمایشی"
}
```

نام، تلفن و آدرس گیرنده الزامی‌اند و باید به‌صورت متن ارسال شوند. فرانت فقط اقلام و اطلاعات گیرنده را می‌فرستد؛ بک‌اند قیمت کالاها، هزینهٔ ارسال و مبلغ نهایی را محاسبه و روی سفارش ذخیره می‌کند.

نمونهٔ پاسخ موفق — `201 Created`:

```json
{
  "order_id": 3,
  "status": "pending",
  "subtotal": 50000,
  "shipping_fee": 30000,
  "total": 80000
}
```

`order_id` شمارهٔ سفارش ثبت‌شده است؛ عدد `3` فقط یک مثال است. وضعیت `pending` به معنی پرداخت موفق نیست. این نسخه تا ثبت سفارش پیش می‌رود و هنوز به درگاه پرداخت وصل نیست.

### خطاهای تست‌شدهٔ ثبت سفارش

| کد پاسخ | حالت | نمونهٔ پاسخ |
| --- | --- | --- |
| `400 Bad Request` | تعداد صفر یا منفی | `{"error":"تعداد باید عدد صحیح مثبت باشد"}` |
| `409 Conflict` | مجموع تعداد یک محصول بیشتر از موجودی است | `{"error":"موجودی کافی نیست","available_stock":12,"product_id":1}` |

اگر یک محصول در چند ردیف جدا ارسال شود، مجموع تعداد آن با موجودی مقایسه می‌شود. در پاسخ `409`، مقدار `available_stock` موجودی قابل‌دسترس همان محصول است.