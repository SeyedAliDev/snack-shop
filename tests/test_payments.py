import base64
import io
import json
import logging
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError, URLError
from unittest import mock

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

TEST_DB_DIR = tempfile.mkdtemp(prefix="snack-shop-test-")
TEST_DB_PATH = os.path.join(TEST_DB_DIR, "test.db")
TEST_UPLOAD_DIR = os.path.join(TEST_DB_DIR, "uploads")

os.environ["SHOP_DATABASE_URI"] = "sqlite:///" + TEST_DB_PATH
os.environ["SHOP_UPLOAD_DIR"] = TEST_UPLOAD_DIR
os.environ["SHOP_SECRET_KEY"] = "test-secret-key"
os.environ["SHOP_ADMIN_PASSWORD"] = "test-admin-password"
os.environ["ZARINPAL_MODE"] = "sandbox"
os.environ["ZARINPAL_MERCHANT_ID"] = "11111111-1111-1111-1111-111111111111"
os.environ["ZARINPAL_CALLBACK_URL"] = (
    "http://127.0.0.1:5000/api/v1/payments/zarinpal/callback"
)
os.environ.pop("ZARINPAL_TIMEOUT_SECONDS", None)

import app as app_module  # noqa: E402
import zarinpal  # noqa: E402
from app import (  # noqa: E402
    Order,
    OrderItem,
    Payment,
    Product,
    StoreSetting,
    User,
    app,
    db,
    effective_unit_price,
    product_upload_dir,
)


class FakeHTTPResponse:
    def __init__(self, body, status=200):
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self.status = status

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def fake_http_error(code, body):
    return HTTPError(
        url="https://example.invalid/",
        code=code,
        msg="error",
        hdrs=None,
        fp=io.BytesIO(body.encode("utf-8") if isinstance(body, str) else body),
    )


class ZarinpalConfigTests(unittest.TestCase):
    def valid_env(self, **overrides):
        env = {
            "ZARINPAL_MODE": "sandbox",
            "ZARINPAL_MERCHANT_ID": "11111111-1111-1111-1111-111111111111",
            "ZARINPAL_CALLBACK_URL": "http://127.0.0.1:5000/callback",
        }
        env.update(overrides)
        return env

    def test_sandbox_is_default_and_uses_sandbox_endpoints(self):
        env = self.valid_env()
        env.pop("ZARINPAL_MODE")
        config = zarinpal.load_config(env)
        self.assertEqual(config.mode, "sandbox")
        self.assertEqual(config.timeout, 15.0)
        self.assertEqual(
            config.request_url,
            "https://sandbox.zarinpal.com/pg/v4/payment/request.json",
        )
        self.assertEqual(
            config.verify_url,
            "https://sandbox.zarinpal.com/pg/v4/payment/verify.json",
        )
        self.assertEqual(
            zarinpal.start_pay_url(config.mode, "S123"),
            "https://sandbox.zarinpal.com/pg/StartPay/S123",
        )

    def test_invalid_mode_and_missing_fields(self):
        for env in (
            self.valid_env(ZARINPAL_MODE="production"),
            self.valid_env(ZARINPAL_MERCHANT_ID=""),
            self.valid_env(ZARINPAL_MERCHANT_ID="not-a-uuid"),
            self.valid_env(ZARINPAL_CALLBACK_URL=""),
            self.valid_env(ZARINPAL_CALLBACK_URL="ftp://example.com/cb"),
            self.valid_env(ZARINPAL_TIMEOUT_SECONDS="0"),
            self.valid_env(ZARINPAL_TIMEOUT_SECONDS="abc"),
            self.valid_env(ZARINPAL_TIMEOUT_SECONDS="61"),
        ):
            with self.assertRaises(zarinpal.ZarinpalConfigError):
                zarinpal.load_config(env)

    def test_live_requires_explicit_mode_real_merchant_and_https_callback(self):
        valid_live = self.valid_env(
            ZARINPAL_MODE="live",
            ZARINPAL_MERCHANT_ID="a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
            ZARINPAL_CALLBACK_URL="https://shop.example.com/api/v1/payments/zarinpal/callback",
        )
        config = zarinpal.load_config(valid_live)
        self.assertEqual(config.mode, "live")
        self.assertEqual(
            config.request_url,
            "https://payment.zarinpal.com/pg/v4/payment/request.json",
        )
        self.assertEqual(
            config.verify_url,
            "https://payment.zarinpal.com/pg/v4/payment/verify.json",
        )
        self.assertEqual(
            zarinpal.start_pay_url(config.mode, "A123"),
            "https://payment.zarinpal.com/pg/StartPay/A123",
        )

        for bad in (
            self.valid_env(
                ZARINPAL_MODE="live",
                ZARINPAL_MERCHANT_ID="11111111-1111-1111-1111-111111111111",
                ZARINPAL_CALLBACK_URL="https://shop.example.com/cb",
            ),
            self.valid_env(
                ZARINPAL_MODE="live",
                ZARINPAL_MERCHANT_ID="a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
                ZARINPAL_CALLBACK_URL="http://shop.example.com/cb",
            ),
            self.valid_env(
                ZARINPAL_MODE="live",
                ZARINPAL_MERCHANT_ID="a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
                ZARINPAL_CALLBACK_URL="https://127.0.0.1/cb",
            ),
        ):
            with self.assertRaises(zarinpal.ZarinpalConfigError):
                zarinpal.load_config(bad)

    def test_request_payment_posts_expected_json(self):
        config = zarinpal.load_config(self.valid_env())
        captured = {}

        def opener(req, timeout=None):
            captured["url"] = req.full_url
            captured["timeout"] = timeout
            captured["payload"] = json.loads(req.data.decode("utf-8"))
            return FakeHTTPResponse(
                json.dumps(
                    {"data": {"code": 100, "authority": "S000000000000000000000000000000000000000001"}, "errors": []}
                )
            )

        result = zarinpal.request_payment(
            config, 800000, "سفارش 1", order_id=1, opener=opener
        )
        self.assertEqual(result["code"], 100)
        self.assertEqual(result["authority"], "S000000000000000000000000000000000000000001")
        self.assertEqual(captured["url"], config.request_url)
        self.assertEqual(captured["timeout"], 15.0)
        self.assertEqual(captured["payload"]["amount"], 800000)
        self.assertEqual(captured["payload"]["currency"], "IRR")
        self.assertEqual(captured["payload"]["merchant_id"], config.merchant_id)
        self.assertEqual(captured["payload"]["callback_url"], config.callback_url)

    def test_request_gateway_rejection_and_temporary_errors(self):
        config = zarinpal.load_config(self.valid_env())

        def rejected(req, timeout=None):
            return FakeHTTPResponse(
                json.dumps({"data": [], "errors": {"code": -9, "message": "bad"}}),
                status=400,
            )

        with self.assertRaises(zarinpal.GatewayRejected) as ctx:
            zarinpal.request_payment(config, 1000, "x", opener=rejected)
        self.assertEqual(ctx.exception.code, -9)

        def bad_json(req, timeout=None):
            return FakeHTTPResponse("not json", status=200)

        with self.assertRaises(zarinpal.GatewayTemporaryError):
            zarinpal.request_payment(config, 1000, "x", opener=bad_json)

        def server_error(req, timeout=None):
            return FakeHTTPResponse("oops", status=502)

        with self.assertRaises(zarinpal.GatewayTemporaryError):
            zarinpal.request_payment(config, 1000, "x", opener=server_error)

        def timeout_error(req, timeout=None):
            raise socket.timeout("timed out")

        with self.assertRaises(zarinpal.GatewayTemporaryError):
            zarinpal.request_payment(config, 1000, "x", opener=timeout_error)

        def url_error(req, timeout=None):
            raise URLError(ConnectionRefusedError("refused"))

        with self.assertRaises(zarinpal.GatewayTemporaryError):
            zarinpal.request_payment(config, 1000, "x", opener=url_error)

    def test_verify_parses_100_and_101_without_card_details(self):
        captured = {}

        def opener_100(req, timeout=None):
            captured["url"] = req.full_url
            captured["payload"] = json.loads(req.data.decode("utf-8"))
            return FakeHTTPResponse(
                json.dumps(
                    {
                        "data": {
                            "code": 100,
                            "ref_id": 123456,
                            "card_pan": "502229******5995",
                            "card_hash": "SECRET_HASH",
                        },
                        "errors": [],
                    }
                )
            )

        result = zarinpal.verify_payment(
            "sandbox", "merchant-id", 800000, "S123", opener=opener_100
        )
        self.assertEqual(result, {"code": 100, "ref_id": 123456})
        self.assertEqual(captured["url"], "https://sandbox.zarinpal.com/pg/v4/payment/verify.json")
        self.assertEqual(
            captured["payload"],
            {"merchant_id": "merchant-id", "amount": 800000, "authority": "S123"},
        )

        def opener_101(req, timeout=None):
            return FakeHTTPResponse(
                json.dumps({"data": {"code": 101, "ref_id": 55}, "errors": []})
            )

        result = zarinpal.verify_payment(
            "live", "merchant-id", 800000, "A123", opener=opener_101
        )
        self.assertEqual(result, {"code": 101, "ref_id": 55})

    def test_verify_rejection_and_temporary_errors(self):
        def verify_error(req, timeout=None):
            return FakeHTTPResponse(
                json.dumps({"data": [], "errors": {"code": -51, "message": "failed"}}),
                status=422,
            )

        with self.assertRaises(zarinpal.GatewayRejected) as ctx:
            zarinpal.verify_payment("sandbox", "m", 1000, "S1", opener=verify_error)
        self.assertEqual(ctx.exception.code, -51)

        def verify_temp_code(req, timeout=None):
            return FakeHTTPResponse(
                json.dumps({"data": [], "errors": {"code": -52, "message": "temp"}}),
                status=200,
            )

        with self.assertRaises(zarinpal.GatewayTemporaryError):
            zarinpal.verify_payment("sandbox", "m", 1000, "S1", opener=verify_temp_code)

        def verify_timeout(req, timeout=None):
            raise socket.timeout("timed out")

        with self.assertRaises(zarinpal.GatewayTemporaryError):
            zarinpal.verify_payment("sandbox", "m", 1000, "S1", opener=verify_timeout)

        def verify_bad_json(req, timeout=None):
            return FakeHTTPResponse("<html>error</html>", status=200)

        with self.assertRaises(zarinpal.GatewayTemporaryError):
            zarinpal.verify_payment("sandbox", "m", 1000, "S1", opener=verify_bad_json)


class PaymentFlowTests(unittest.TestCase):
    AUTHORITY_1 = "S000000000000000000000000000000000000000001"
    AUTHORITY_2 = "S000000000000000000000000000000000000000002"

    @classmethod
    def setUpClass(cls):
        env = os.environ.copy()
        result = subprocess.run(
            [sys.executable, "-m", "flask", "--app", "app:app", "db", "upgrade"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(
                "Test migration failed:\n" + result.stdout + "\n" + result.stderr
            )

    def setUp(self):
        with app.app_context():
            Payment.query.delete()
            Order.__table__.delete()
            Product.query.delete()
            User.query.delete()
            settings = db.session.get(StoreSetting, 1)
            if settings is None:
                db.session.add(
                    StoreSetting(
                        id=1,
                        shipping_fee=30000,
                        min_order_amount=0,
                        support_phone="",
                    )
                )
            else:
                settings.shipping_fee = 30000
                settings.min_order_amount = 0
                settings.support_phone = ""
            db.session.commit()
            product = Product(
                name="چیپس نمکی",
                price=25000,
                stock=10,
                category="چیپس",
                weight_grams=100,
            )
            db.session.add(product)
            db.session.commit()
            self.product_id = product.id

        self.client_a = app.test_client()
        self.client_b = app.test_client()
        self.register(self.client_a, "09120000001", "کاربر اول")
        self.register(self.client_b, "09120000002", "کاربر دوم")
        self.order_a = self.create_order(self.client_a)
        self.order_b = self.create_order(self.client_b)

    def register(self, client, phone, name):
        response = client.post(
            "/api/v1/auth/register",
            json={"name": name, "phone": phone, "password": "password123"},
        )
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()["user"]

    def create_order(self, client, quantity=2):
        response = client.post(
            "/api/v1/orders",
            json={
                "items": [{"product_id": self.product_id, "quantity": quantity}],
                "recipient_name": "گیرنده تست",
                "recipient_phone": "09120000000",
                "shipping_address": "آدرس تست",
            },
        )
        self.assertEqual(response.status_code, 201, response.get_json())
        data = response.get_json()
        # 2 * 25000 + 30000 shipping = 80000 Toman
        if quantity == 2:
            self.assertEqual(data["total"], 80000)
        return data["order_id"]

    def start_payment(self, client, order_id, authority=None, extra=None, status=201):
        body = {"order_id": order_id}
        if extra:
            body.update(extra)
        with mock.patch(
            "zarinpal.request_payment",
            return_value={"code": 100, "authority": authority or self.AUTHORITY_1},
        ) as request_mock:
            response = client.post("/api/v1/payments", json=body)
        self.assertEqual(response.status_code, status, response.get_json())
        return response, request_mock

    def callback(self, authority, status="OK"):
        return app.test_client().get(
            "/api/v1/payments/zarinpal/callback",
            query_string={"Authority": authority, "Status": status},
        )

    def test_existing_guest_owned_order_cannot_be_paid(self):
        with app.app_context():
            legacy_order = Order(
                user_id=None,
                status="pending",
                subtotal=25000,
                shipping_fee=30000,
                total=55000,
            )
            db.session.add(legacy_order)
            db.session.commit()
            legacy_id = legacy_order.id
        with mock.patch("zarinpal.request_payment") as request_mock:
            response = self.client_a.post(
                "/api/v1/payments", json={"order_id": legacy_id}
            )
            request_mock.assert_not_called()
        self.assertEqual(response.status_code, 403)

    def test_existing_products_and_cart_quote_still_work(self):
        response = self.client_a.get("/api/v1/products")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["products"])
        response = self.client_a.post(
            "/api/v1/cart/quote",
            json={"items": [{"product_id": self.product_id, "quantity": 2}]},
        )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["subtotal"], 50000)
        self.assertEqual(data["shipping_fee"], 30000)
        self.assertEqual(data["total"], 80000)
        self.assertEqual(
            self.client_a.get(f"/api/v1/products/{self.product_id}").status_code, 200
        )

    def test_order_creation_requires_login(self):
        response = app.test_client().post(
            "/api/v1/orders",
            json={
                "items": [{"product_id": self.product_id, "quantity": 1}],
                "recipient_name": "x",
                "recipient_phone": "09120000000",
                "shipping_address": "y",
            },
        )
        self.assertEqual(response.status_code, 401)

    def test_payment_routes_require_auth_and_ownership(self):
        anon = app.test_client()
        self.assertEqual(
            anon.post("/api/v1/payments", json={"order_id": self.order_a}).status_code,
            401,
        )
        self.assertEqual(
            anon.get(f"/api/v1/orders/{self.order_a}/payment").status_code, 401
        )
        with mock.patch("zarinpal.request_payment") as request_mock:
            response = self.client_b.post(
                "/api/v1/payments", json={"order_id": self.order_a}
            )
            self.assertEqual(response.status_code, 403)
            request_mock.assert_not_called()
            response = self.client_b.get(f"/api/v1/orders/{self.order_a}/payment")
            self.assertEqual(response.status_code, 403)
            response = self.client_a.post("/api/v1/payments", json={"order_id": 999999})
            self.assertEqual(response.status_code, 404)

    def test_start_payment_tampered_amount_ignored_and_idempotent(self):
        response, request_mock = self.start_payment(
            self.client_a,
            self.order_a,
            extra={"amount": 1, "amount_rial": 1, "total": 1, "price": 1},
        )
        data = response.get_json()
        self.assertEqual(data["payment_id"] > 0, True)
        self.assertEqual(data["order_id"], self.order_a)
        self.assertEqual(data["status"], "pending")
        self.assertEqual(data["amount_rial"], 800000)
        self.assertEqual(data["environment"], "sandbox")
        self.assertEqual(data["authority"], self.AUTHORITY_1)
        self.assertEqual(
            data["payment_url"],
            "https://sandbox.zarinpal.com/pg/StartPay/" + self.AUTHORITY_1,
        )
        request_mock.assert_called_once()
        args, kwargs = request_mock.call_args
        config = args[0]
        self.assertEqual(config.mode, "sandbox")
        self.assertEqual(kwargs["amount_rial"], 800000)

        with app.app_context():
            payment = db.session.get(Payment, data["payment_id"])
            self.assertEqual(payment.amount_rial, 800000)
            self.assertEqual(payment.status, "pending")
            self.assertEqual(payment.environment, "sandbox")
            self.assertEqual(payment.ref_id, None)
            self.assertEqual(Payment.query.count(), 1)

        # repeated request returns the same active attempt and does not call gateway again
        with mock.patch("zarinpal.request_payment") as again:
            second = self.client_a.post(
                "/api/v1/payments", json={"order_id": self.order_a}
            )
            again.assert_not_called()
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.get_json()["payment_id"], data["payment_id"])
        self.assertEqual(second.get_json()["payment_url"], data["payment_url"])

    def test_successful_verify_100_finalizes_order_once(self):
        started, _ = self.start_payment(self.client_a, self.order_a)
        payment_id = started.get_json()["payment_id"]

        with mock.patch(
            "zarinpal.verify_payment",
            return_value={"code": 100, "ref_id": 987654321},
        ) as verify_mock:
            response = self.callback(self.AUTHORITY_1, "OK")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "paid"})
        verify_mock.assert_called_once()
        args, kwargs = verify_mock.call_args
        self.assertEqual(args[0], "sandbox")
        self.assertEqual(args[1], "11111111-1111-1111-1111-111111111111")
        self.assertEqual(args[2], 800000)
        self.assertEqual(args[3], self.AUTHORITY_1)

        with app.app_context():
            payment = db.session.get(Payment, payment_id)
            order = db.session.get(Order, self.order_a)
            self.assertEqual(payment.status, "paid")
            self.assertEqual(payment.ref_id, 987654321)
            self.assertIsNotNone(payment.verified_at)
            self.assertEqual(order.status, "paid")

        # Owner can see status + ref_id; response contains no card details.
        status_response = self.client_a.get(f"/api/v1/orders/{self.order_a}/payment")
        self.assertEqual(status_response.status_code, 200)
        status_data = status_response.get_json()
        self.assertEqual(status_data["order_status"], "paid")
        self.assertEqual(status_data["payment"]["status"], "paid")
        self.assertEqual(status_data["payment"]["ref_id"], 987654321)
        self.assertNotIn("card_pan", json.dumps(status_data))
        self.assertNotIn("card_hash", json.dumps(status_data))

        # Duplicate callback must not verify or finalize again.
        with mock.patch("zarinpal.verify_payment") as verify_again:
            duplicate = self.callback(self.AUTHORITY_1, "OK")
            verify_again.assert_not_called()
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(duplicate.get_json(), {"status": "paid"})

        # Paid order cannot be sent to gateway again.
        with mock.patch("zarinpal.request_payment") as request_mock:
            again = self.client_a.post(
                "/api/v1/payments", json={"order_id": self.order_a}
            )
            request_mock.assert_not_called()
        self.assertEqual(again.status_code, 409)
        self.assertIn("پرداخت شده", again.get_json()["error"])

    def test_verify_101_recovers_after_failure_between_verify_and_save(self):
        started, _ = self.start_payment(self.client_a, self.order_a)
        payment_id = started.get_json()["payment_id"]

        with mock.patch(
            "zarinpal.verify_payment",
            return_value={"code": 100, "ref_id": 12345},
        ) as verify_mock, mock.patch.object(
            app_module, "finalize_payment_success", side_effect=RuntimeError("db down")
        ):
            response = self.callback(self.AUTHORITY_1, "OK")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"status": "pending"})
        self.assertEqual(verify_mock.call_count, 1)

        with app.app_context():
            payment = db.session.get(Payment, payment_id)
            order = db.session.get(Order, self.order_a)
            self.assertEqual(payment.status, "verification_pending")
            self.assertEqual(order.status, "pending")
            self.assertIsNone(payment.ref_id)

        # Gateway already verified; retry gets 101 and still finalizes exactly once.
        with mock.patch(
            "zarinpal.verify_payment",
            return_value={"code": 101, "ref_id": 12345},
        ) as verify_mock:
            response = self.callback(self.AUTHORITY_1, "OK")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "paid"})
        self.assertEqual(verify_mock.call_count, 1)

        with app.app_context():
            payment = db.session.get(Payment, payment_id)
            order = db.session.get(Order, self.order_a)
            self.assertEqual(payment.status, "paid")
            self.assertEqual(payment.ref_id, 12345)
            self.assertEqual(order.status, "paid")

    def test_stale_verifying_record_can_be_recovered_with_101(self):
        started, _ = self.start_payment(self.client_a, self.order_a)
        payment_id = started.get_json()["payment_id"]
        with app.app_context():
            payment = db.session.get(Payment, payment_id)
            payment.status = "verifying"
            payment.updated_at = app_module.utcnow() - app_module.timedelta(seconds=120)
            db.session.commit()

        with mock.patch(
            "zarinpal.verify_payment",
            return_value={"code": 101, "ref_id": 777},
        ):
            response = self.callback(self.AUTHORITY_1, "OK")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "paid"})
        with app.app_context():
            payment = db.session.get(Payment, payment_id)
            self.assertEqual(payment.ref_id, 777)
            self.assertEqual(payment.status, "paid")

    def test_fresh_verifying_callback_returns_processing(self):
        started, _ = self.start_payment(self.client_a, self.order_a)
        payment_id = started.get_json()["payment_id"]
        with app.app_context():
            payment = db.session.get(Payment, payment_id)
            payment.status = "verifying"
            payment.updated_at = app_module.utcnow()
            db.session.commit()

        with mock.patch("zarinpal.verify_payment") as verify_mock:
            response = self.callback(self.AUTHORITY_1, "OK")
            verify_mock.assert_not_called()
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.get_json(), {"status": "processing"})

    def test_canceled_payment_stays_pending_and_allows_new_attempt(self):
        started, _ = self.start_payment(self.client_a, self.order_a)
        payment_id = started.get_json()["payment_id"]

        with mock.patch("zarinpal.verify_payment") as verify_mock:
            response = self.callback(self.AUTHORITY_1, "NOK")
            verify_mock.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "canceled"})

        with app.app_context():
            payment = db.session.get(Payment, payment_id)
            order = db.session.get(Order, self.order_a)
            self.assertEqual(payment.status, "canceled")
            self.assertEqual(order.status, "pending")
            self.assertIsNone(payment.ref_id)

        with mock.patch(
            "zarinpal.request_payment",
            return_value={"code": 100, "authority": self.AUTHORITY_2},
        ) as request_mock:
            second = self.client_a.post(
                "/api/v1/payments", json={"order_id": self.order_a}
            )
        self.assertEqual(second.status_code, 201)
        self.assertNotEqual(second.get_json()["payment_id"], payment_id)
        self.assertEqual(second.get_json()["authority"], self.AUTHORITY_2)
        self.assertEqual(request_mock.call_count, 1)

    def test_unknown_authority_returns_generic_404(self):
        with mock.patch("zarinpal.verify_payment") as verify_mock:
            response = self.callback("S_UNKNOWN_AUTHORITY", "OK")
            verify_mock.assert_not_called()
        self.assertEqual(response.status_code, 404)
        data = response.get_json()
        self.assertEqual(data, {"error": "پرداخت پیدا نشد"})
        text = json.dumps(data)
        self.assertNotIn("order", text)
        self.assertNotIn("0912", text)

    def test_verify_rejection_with_50_marks_failed_not_paid(self):
        started, _ = self.start_payment(self.client_a, self.order_a)
        payment_id = started.get_json()["payment_id"]
        with mock.patch(
            "zarinpal.verify_payment",
            side_effect=zarinpal.GatewayRejected(-50, "amount mismatch"),
        ) as verify_mock:
            response = self.callback(self.AUTHORITY_1, "OK")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "failed"})
        self.assertEqual(verify_mock.call_count, 1)
        with app.app_context():
            payment = db.session.get(Payment, payment_id)
            order = db.session.get(Order, self.order_a)
            self.assertEqual(payment.status, "failed")
            self.assertEqual(order.status, "pending")

        # Duplicate callback does not call verify again or finalize.
        with mock.patch("zarinpal.verify_payment") as verify_again:
            duplicate = self.callback(self.AUTHORITY_1, "OK")
            verify_again.assert_not_called()
        self.assertEqual(duplicate.get_json(), {"status": "failed"})

    def test_verify_timeout_keeps_pending_and_can_retry(self):
        started, _ = self.start_payment(self.client_a, self.order_a)
        payment_id = started.get_json()["payment_id"]

        with mock.patch(
            "zarinpal.verify_payment",
            side_effect=zarinpal.GatewayTemporaryError("timeout"),
        ) as verify_mock:
            response = self.callback(self.AUTHORITY_1, "OK")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"status": "pending"})
        self.assertEqual(verify_mock.call_count, 1)

        with app.app_context():
            payment = db.session.get(Payment, payment_id)
            order = db.session.get(Order, self.order_a)
            self.assertEqual(payment.status, "verification_pending")
            self.assertEqual(order.status, "pending")
            self.assertIsNone(payment.ref_id)

        # A new payment attempt is blocked while verification is pending.
        with mock.patch("zarinpal.request_payment") as request_mock:
            blocked = self.client_a.post(
                "/api/v1/payments", json={"order_id": self.order_a}
            )
            request_mock.assert_not_called()
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.get_json()["status"], "verification_pending")

        with mock.patch(
            "zarinpal.verify_payment",
            return_value={"code": 100, "ref_id": 4242},
        ) as verify_mock:
            response = self.callback(self.AUTHORITY_1, "OK")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "paid"})
        self.assertEqual(verify_mock.call_count, 1)
        with app.app_context():
            payment = db.session.get(Payment, payment_id)
            order = db.session.get(Order, self.order_a)
            self.assertEqual(payment.status, "paid")
            self.assertEqual(payment.ref_id, 4242)
            self.assertEqual(order.status, "paid")

    def test_request_timeout_records_unknown_and_does_not_retry_gateway(self):
        with mock.patch(
            "zarinpal.request_payment",
            side_effect=zarinpal.GatewayTemporaryError("timeout"),
        ) as request_mock:
            response = self.client_a.post(
                "/api/v1/payments", json={"order_id": self.order_a}
            )
            self.assertEqual(response.status_code, 504)
            self.assertEqual(response.get_json()["status"], "request_unknown")
            self.assertEqual(request_mock.call_count, 1)

            with app.app_context():
                payments = Payment.query.all()
                self.assertEqual(len(payments), 1)
                self.assertEqual(payments[0].status, "request_unknown")
                self.assertIsNone(payments[0].authority)
                order = db.session.get(Order, self.order_a)
                self.assertEqual(order.status, "pending")

            second = self.client_a.post(
                "/api/v1/payments", json={"order_id": self.order_a}
            )
            self.assertEqual(second.status_code, 409)
            self.assertEqual(second.get_json()["status"], "request_unknown")
            self.assertEqual(request_mock.call_count, 1)
            with app.app_context():
                self.assertEqual(Payment.query.count(), 1)

    def test_request_rejection_marks_failed_and_allows_new_attempt(self):
        with mock.patch(
            "zarinpal.request_payment",
            side_effect=zarinpal.GatewayRejected(-9, "validation"),
        ) as request_mock:
            first = self.client_a.post(
                "/api/v1/payments", json={"order_id": self.order_a}
            )
            self.assertEqual(first.status_code, 502)
            self.assertEqual(request_mock.call_count, 1)

        with app.app_context():
            payment = Payment.query.one()
            self.assertEqual(payment.status, "failed")

        with mock.patch(
            "zarinpal.request_payment",
            return_value={"code": 100, "authority": self.AUTHORITY_2},
        ) as request_mock:
            second = self.client_a.post(
                "/api/v1/payments", json={"order_id": self.order_a}
            )
        self.assertEqual(second.status_code, 201)
        self.assertEqual(second.get_json()["authority"], self.AUTHORITY_2)
        with app.app_context():
            self.assertEqual(Payment.query.count(), 2)

    def test_config_error_returns_503_without_creating_payment(self):
        with mock.patch(
            "zarinpal.load_config",
            side_effect=zarinpal.ZarinpalConfigError("missing ZARINPAL_MERCHANT_ID"),
        ), mock.patch("zarinpal.request_payment") as request_mock:
            response = self.client_a.post(
                "/api/v1/payments", json={"order_id": self.order_a}
            )
            request_mock.assert_not_called()
        self.assertEqual(response.status_code, 503)
        with app.app_context():
            self.assertEqual(Payment.query.count(), 0)

    def test_invalid_start_payload_and_empty_status(self):
        for payload in (
            {},
            {"order_id": "1"},
            {"order_id": True},
            {"order_id": 0},
            {"order_id": -5},
        ):
            response = self.client_a.post("/api/v1/payments", json=payload)
            self.assertEqual(response.status_code, 400, payload)

        response = self.client_a.get(f"/api/v1/orders/{self.order_a}/payment")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {"order_id": self.order_a, "order_status": "pending", "payment": None},
        )

    def test_concurrent_start_creates_only_one_active_payment(self):
        barrier = threading.Barrier(2)
        results = []
        errors = []

        def slow_request(*args, **kwargs):
            time.sleep(0.3)
            return {"code": 100, "authority": self.AUTHORITY_1}

        def worker():
            client = app.test_client()
            login = client.post(
                "/api/v1/auth/login",
                json={"phone": "09120000001", "password": "password123"},
            )
            assert login.status_code == 200
            try:
                barrier.wait(timeout=5)
                response = client.post(
                    "/api/v1/payments", json={"order_id": self.order_a}
                )
                results.append(response.status_code)
            except Exception as exc:  # pragma: no cover - diagnostic
                errors.append(repr(exc))

        with mock.patch("zarinpal.request_payment", side_effect=slow_request) as request_mock:
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [201, 409])
        self.assertEqual(request_mock.call_count, 1)
        with app.app_context():
            self.assertEqual(Payment.query.count(), 1)

    def test_concurrent_callbacks_verify_and_finalize_once(self):
        started, _ = self.start_payment(self.client_a, self.order_a)
        payment_id = started.get_json()["payment_id"]
        barrier = threading.Barrier(2)
        results = []
        errors = []

        def slow_verify(*args, **kwargs):
            time.sleep(0.3)
            return {"code": 100, "ref_id": 999}

        def worker():
            client = app.test_client()
            try:
                barrier.wait(timeout=5)
                response = client.get(
                    "/api/v1/payments/zarinpal/callback",
                    query_string={"Authority": self.AUTHORITY_1, "Status": "OK"},
                )
                results.append((response.status_code, response.get_json()))
            except Exception as exc:  # pragma: no cover - diagnostic
                errors.append(repr(exc))

        with mock.patch("zarinpal.verify_payment", side_effect=slow_verify) as verify_mock:
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(verify_mock.call_count, 1)
        statuses = sorted(item[1]["status"] for item in results)
        self.assertEqual(statuses, ["paid", "processing"])
        with app.app_context():
            payment = db.session.get(Payment, payment_id)
            order = db.session.get(Order, self.order_a)
            self.assertEqual(payment.status, "paid")
            self.assertEqual(payment.ref_id, 999)
            self.assertEqual(order.status, "paid")

    def test_logs_do_not_contain_card_data(self):
        started, _ = self.start_payment(self.client_a, self.order_a)
        payment_id = started.get_json()["payment_id"]
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logger = app.logger
        logger.addHandler(handler)
        try:
            with mock.patch(
                "zarinpal.verify_payment",
                return_value={"code": 100, "ref_id": 111, "card_pan": "502229******5995"},
            ):
                response = self.callback(self.AUTHORITY_1, "OK")
        finally:
            logger.removeHandler(handler)
        self.assertEqual(response.status_code, 200)
        logs = stream.getvalue()
        self.assertNotIn("502229", logs)
        self.assertNotIn("password", logs)
        with app.app_context():
            payment = db.session.get(Payment, payment_id)
            self.assertEqual(payment.ref_id, 111)


class ShopAdminTestBase(unittest.TestCase):
    AUTH = {
        "Authorization": "Basic "
        + base64.b64encode(b"admin:test-admin-password").decode()
    }

    @classmethod
    def setUpClass(cls):
        env = os.environ.copy()
        result = subprocess.run(
            [sys.executable, "-m", "flask", "--app", "app:app", "db", "upgrade"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(
                "Test migration failed:\n" + result.stdout + "\n" + result.stderr
            )

    def setUp(self):
        with app.app_context():
            for model in (Payment, OrderItem, Order, Product, User, StoreSetting):
                model.query.delete()
            db.session.add(
                StoreSetting(
                    id=1,
                    shipping_fee=30000,
                    min_order_amount=0,
                    support_phone="",
                )
            )
            db.session.commit()
        if os.path.isdir(TEST_UPLOAD_DIR):
            shutil.rmtree(TEST_UPLOAD_DIR)

    def png_bytes(self, color=(200, 40, 40), size=(32, 24)):
        buffer = io.BytesIO()
        Image.new("RGB", size, color).save(buffer, format="PNG")
        return buffer.getvalue()

    def admin_form(self, path):
        client = app.test_client()
        response = client.get(path, headers=self.AUTH)
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        match = re.search(
            r'name="csrf_token"[^>]*value="([^"]+)"', html
        )
        if match is None:
            fallback = client.get("/admin/product/new/", headers=self.AUTH)
            self.assertEqual(fallback.status_code, 200)
            match = re.search(
                r'name="csrf_token"[^>]*value="([^"]+)"',
                fallback.get_data(as_text=True),
            )
        self.assertIsNotNone(match, "CSRF token not found in admin form")
        return client, match.group(1), html

    def product_form_data(self, token, **overrides):
        data = {
            "csrf_token": token,
            "name": "محصول تست",
            "description": "توضیح تست",
            "price": "25000",
            "discount_percent": "0",
            "stock": "5",
            "low_stock_threshold": "2",
            "category": "اسنک",
            "weight_grams": "100",
            "is_active": "y",
            "image_url": "",
        }
        data.update(overrides)
        return {key: value for key, value in data.items() if value is not None}

    def create_product_via_admin(
        self, image_bytes=None, filename="product.png", **overrides
    ):
        client, token, _ = self.admin_form("/admin/product/new/")
        data = self.product_form_data(token, **overrides)
        if image_bytes is not None:
            data["image_upload"] = (io.BytesIO(image_bytes), filename)
        response = client.post(
            "/admin/product/new/",
            headers=self.AUTH,
            data=data,
            content_type="multipart/form-data",
        )
        return client, token, response

    def edit_product_via_admin(
        self, product_id, image_bytes=None, filename="product.png", **overrides
    ):
        client, token, _ = self.admin_form(
            f"/admin/product/edit/?id={product_id}"
        )
        with app.app_context():
            product = db.session.get(Product, product_id)
            is_active = overrides.pop(
                "is_active", "y" if product.is_active else None
            )
            data = self.product_form_data(
                token,
                name=overrides.pop("name", product.name),
                description=overrides.pop("description", product.description or ""),
                price=str(overrides.pop("price", product.price)),
                discount_percent=str(
                    overrides.pop("discount_percent", product.discount_percent)
                ),
                stock=str(overrides.pop("stock", product.stock)),
                low_stock_threshold=str(
                    overrides.pop(
                        "low_stock_threshold", product.low_stock_threshold
                    )
                ),
                category=overrides.pop("category", product.category or ""),
                weight_grams=str(
                    overrides.pop(
                        "weight_grams", product.weight_grams
                        if product.weight_grams is not None
                        else ""
                    )
                ),
                image_url=overrides.pop("image_url", product.image_url or ""),
                is_active=is_active,
                **overrides,
            )
        if image_bytes is not None:
            data["image_upload"] = (io.BytesIO(image_bytes), filename)
        response = client.post(
            f"/admin/product/edit/?id={product_id}",
            headers=self.AUTH,
            data=data,
            content_type="multipart/form-data",
        )
        return client, token, response

    def register(self, client, phone="09120000001", name="مشتری تست"):
        response = client.post(
            "/api/v1/auth/register",
            json={"name": name, "phone": phone, "password": "password123"},
        )
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()["user"]

    def create_order(self, client, product_id, quantity=1):
        return client.post(
            "/api/v1/orders",
            json={
                "items": [{"product_id": product_id, "quantity": quantity}],
                "recipient_name": "گیرنده تست",
                "recipient_phone": "09120000000",
                "shipping_address": "آدرس تست",
            },
        )


class ProductAdminTests(ShopAdminTestBase):
    def test_admin_upload_create_image_and_discount_api(self):
        png = self.png_bytes()
        client, token, response = self.create_product_via_admin(
            image_bytes=png,
            filename="../../evil name.png",
            name="چیپس ویژه",
            description="توضیح محصول",
            price="80000",
            discount_percent="15",
            stock="4",
            low_stock_threshold="2",
            category="چیپس",
            weight_grams="120",
        )
        self.assertEqual(response.status_code, 302)
        with app.app_context():
            product = Product.query.one()
            product_id = product.id
            self.assertEqual(product.name, "چیپس ویژه")
            self.assertEqual(product.description, "توضیح محصول")
            self.assertEqual(product.price, 80000)
            self.assertEqual(product.discount_percent, 15)
            self.assertEqual(product.stock, 4)
            self.assertEqual(product.low_stock_threshold, 2)
            self.assertTrue(product.is_active)
            self.assertRegex(
                product.image_url, r"^/uploads/products/[0-9a-f]{32}\.png$"
            )
            stored_name = product.image_url.rsplit("/", 1)[1]
            stored_path = os.path.join(product_upload_dir(), stored_name)
            self.assertTrue(os.path.isfile(stored_path))
            with open(stored_path, "rb") as handle:
                self.assertEqual(handle.read(), png)

        image_response = app.test_client().get(product.image_url)
        self.assertEqual(image_response.status_code, 200)
        self.assertEqual(image_response.mimetype, "image/png")
        self.assertEqual(image_response.data, png)

        listed = app.test_client().get("/api/v1/products").get_json()["products"]
        self.assertEqual(listed[0]["price"], 80000)
        self.assertEqual(listed[0]["discount_percent"], 15)
        self.assertEqual(listed[0]["effective_price"], 68000)
        self.assertEqual(listed[0]["description"], "توضیح محصول")
        self.assertEqual(listed[0]["image_url"], product.image_url)
        detail = app.test_client().get(f"/api/v1/products/{product_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.get_json()["effective_price"], 68000)

        # Same original filename creates another unique stored name and keeps old link.
        _, _, second_response = self.create_product_via_admin(
            image_bytes=png, filename="../../evil name.png", name="محصول دوم"
        )
        self.assertEqual(second_response.status_code, 302)
        with app.app_context():
            products = Product.query.order_by(Product.id).all()
            self.assertEqual(len(products), 2)
            self.assertNotEqual(products[0].image_url, products[1].image_url)
            self.assertTrue(all("/uploads/products/" in p.image_url for p in products))
        self.assertEqual(len(os.listdir(product_upload_dir())), 2)

    def test_admin_edits_stock_and_low_stock_threshold(self):
        _, _, response = self.create_product_via_admin(
            name="برای موجودی", stock="5", low_stock_threshold="2"
        )
        self.assertEqual(response.status_code, 302)
        with app.app_context():
            product_id = Product.query.one().id
        _, _, edited = self.edit_product_via_admin(
            product_id, stock="1", low_stock_threshold="3"
        )
        self.assertEqual(edited.status_code, 302)
        with app.app_context():
            product = db.session.get(Product, product_id)
            self.assertEqual(product.stock, 1)
            self.assertEqual(product.low_stock_threshold, 3)
        for field in ("stock", "low_stock_threshold"):
            _, _, rejected = self.edit_product_via_admin(
                product_id, **{field: "-1"}
            )
            self.assertEqual(rejected.status_code, 200)
        with app.app_context():
            product = db.session.get(Product, product_id)
            self.assertEqual(product.stock, 1)
            self.assertEqual(product.low_stock_threshold, 3)

    def test_invalid_upload_or_save_failure_preserves_old_image(self):
        png = self.png_bytes((20, 120, 200))
        _, _, response = self.create_product_via_admin(
            image_bytes=png, filename="first.png", name="با عکس"
        )
        self.assertEqual(response.status_code, 302)
        with app.app_context():
            product = Product.query.one()
            product_id = product.id
            old_url = product.image_url
        old_name = old_url.rsplit("/", 1)[1]
        old_path = os.path.join(product_upload_dir(), old_name)
        self.assertTrue(os.path.isfile(old_path))

        invalid_cases = (
            (b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", "x.svg"),
            (b"not really a png", "fake.png"),
        )
        for payload, filename in invalid_cases:
            client, token, response = self.edit_product_via_admin(
                product_id,
                image_bytes=payload,
                filename=filename,
                name="نباید ذخیره شود",
            )
            self.assertEqual(response.status_code, 200)
            self.assertIn("تصویر", response.get_data(as_text=True))
            with app.app_context():
                product = db.session.get(Product, product_id)
                self.assertEqual(product.name, "با عکس")
                self.assertEqual(product.image_url, old_url)
            self.assertEqual(os.listdir(product_upload_dir()), [old_name])
            with open(old_path, "rb") as handle:
                self.assertEqual(handle.read(), png)

        # Oversized upload is rejected server-side before writing.
        with mock.patch.dict(os.environ, {"SHOP_UPLOAD_MAX_BYTES": "50"}):
            _, _, oversized = self.edit_product_via_admin(
                product_id,
                image_bytes=self.png_bytes((1, 2, 3), size=(200, 200)),
                filename="big.png",
            )
        self.assertEqual(oversized.status_code, 200)
        with app.app_context():
            self.assertEqual(db.session.get(Product, product_id).image_url, old_url)
        self.assertEqual(os.listdir(product_upload_dir()), [old_name])

        # Disk failure during saving must not change the old DB link or old file.
        with mock.patch(
            "app.save_product_image", side_effect=OSError("disk full")
        ):
            _, _, failed_save = self.edit_product_via_admin(
                product_id,
                image_bytes=self.png_bytes((9, 9, 9)),
                filename="new.png",
                name="نباید ذخیره شود",
            )
        self.assertEqual(failed_save.status_code, 200)
        with app.app_context():
            product = db.session.get(Product, product_id)
            self.assertEqual(product.name, "با عکس")
            self.assertEqual(product.image_url, old_url)
        self.assertTrue(os.path.isfile(old_path))
        self.assertEqual(os.listdir(product_upload_dir()), [old_name])

        # A database failure after writing the new file also cleans it up and keeps old data/file.
        with mock.patch.object(db.session, "commit", side_effect=RuntimeError("db down")):
            _, _, failed_commit = self.edit_product_via_admin(
                product_id,
                image_bytes=self.png_bytes((11, 22, 33)),
                filename="db-fail.png",
                name="نباید ذخیره شود",
            )
        self.assertEqual(failed_commit.status_code, 200)
        with app.app_context():
            product = db.session.get(Product, product_id)
            self.assertEqual(product.name, "با عکس")
            self.assertEqual(product.image_url, old_url)
        self.assertTrue(os.path.isfile(old_path))
        self.assertEqual(os.listdir(product_upload_dir()), [old_name])

    def test_discount_validation_and_common_calculation(self):
        self.assertEqual(effective_unit_price(80000, 15), 68000)
        self.assertEqual(effective_unit_price(1000, 0), 1000)
        self.assertEqual(effective_unit_price(1000, 100), 0)
        self.assertEqual(effective_unit_price(101, 50), 51)  # 50.5 -> half up
        self.assertEqual(effective_unit_price(1, 50), 1)
        for price, percent in ((100, -1), (100, 101), (100, "15"), (True, 15), (100, True)):
            with self.assertRaises(ValueError):
                effective_unit_price(price, percent)

        client, token, _ = self.admin_form("/admin/product/new/")
        for bad_value in ("-1", "101", "abc", "15.5"):
            response = client.post(
                "/admin/product/new/",
                headers=self.AUTH,
                data=self.product_form_data(token, discount_percent=bad_value),
                content_type="multipart/form-data",
            )
            self.assertEqual(response.status_code, 200, bad_value)
        with app.app_context():
            self.assertEqual(Product.query.count(), 0)

        _, _, accepted = self.create_product_via_admin(
            name="تخفیف صد", price="10000", discount_percent="100"
        )
        self.assertEqual(accepted.status_code, 302)
        with app.app_context():
            product = Product.query.one()
            self.assertEqual(product.discount_percent, 100)
            self.assertEqual(
                effective_unit_price(product.price, product.discount_percent), 0
            )

    def test_stock_and_active_filters(self):
        with app.app_context():
            low = Product(name="کم موجود", price=1000, stock=2, low_stock_threshold=2)
            out = Product(name="ناموجود", price=1000, stock=0, low_stock_threshold=5)
            plenty = Product(name="پرموجودی", price=1000, stock=10, low_stock_threshold=2)
            inactive = Product(
                name="غیرفعال", price=1000, stock=10, low_stock_threshold=2, is_active=False
            )
            db.session.add_all([low, out, plenty, inactive])
            db.session.commit()
            low_id, out_id, plenty_id, inactive_id = (
                low.id,
                out.id,
                plenty.id,
                inactive.id,
            )

        def ids_in(html):
            return {
                int(match)
                for match in re.findall(r"/admin/product/edit/\?id=(\d+)", html)
            }

        client = app.test_client()
        low_html = client.get("/admin/product/?flt0_0=1", headers=self.AUTH).get_data(as_text=True)
        self.assertIn(low_id, ids_in(low_html))
        self.assertNotIn(out_id, ids_in(low_html))
        self.assertNotIn(plenty_id, ids_in(low_html))
        out_html = client.get("/admin/product/?flt0_1=1", headers=self.AUTH).get_data(as_text=True)
        self.assertIn(out_id, ids_in(out_html))
        self.assertNotIn(low_id, ids_in(out_html))
        inactive_html = client.get("/admin/product/?flt0_3=0", headers=self.AUTH).get_data(as_text=True)
        self.assertIn(inactive_id, ids_in(inactive_html))
        self.assertNotIn(plenty_id, ids_in(inactive_html))

    def test_admin_deactivation_hides_product_and_preserves_old_orders(self):
        with app.app_context():
            product = Product(name="فعال", price=25000, stock=5, low_stock_threshold=2)
            db.session.add(product)
            db.session.commit()
            product_id = product.id
        customer = app.test_client()
        self.register(customer)
        order_response = self.create_order(customer, product_id, 1)
        self.assertEqual(order_response.status_code, 201)
        order_id = order_response.get_json()["order_id"]

        admin_client, admin_token, response = self.edit_product_via_admin(
            product_id, is_active=None
        )
        self.assertEqual(response.status_code, 302)
        # Physical deletion is disabled for products.
        delete_response = admin_client.post(
            f"/admin/product/delete/?id={product_id}",
            headers=self.AUTH,
            data={"csrf_token": admin_token},
        )
        self.assertEqual(delete_response.status_code, 302)
        with app.app_context():
            product = db.session.get(Product, product_id)
            self.assertIsNotNone(product)
            self.assertFalse(product.is_active)
            order = db.session.get(Order, order_id)
            item = db.session.get(OrderItem, 1)
            self.assertEqual(item.product_name, "فعال")
            self.assertEqual(order.total, 55000)
            self.assertEqual(item.unit_price, 25000)

        public_client = app.test_client()
        listed = public_client.get("/api/v1/products").get_json()["products"]
        self.assertEqual(listed, [])
        self.assertEqual(
            public_client.get(f"/api/v1/products/{product_id}").status_code, 404
        )
        quote = public_client.post(
            "/api/v1/cart/quote",
            json={"items": [{"product_id": product_id, "quantity": 1}]},
        )
        self.assertEqual(quote.status_code, 409)
        rejected = self.create_order(customer, product_id, 1)
        self.assertEqual(rejected.status_code, 409)

    def test_stock_zero_and_concurrent_last_unit(self):
        with app.app_context():
            zero = Product(name="صفر", price=10000, stock=0)
            last = Product(name="آخرین", price=20000, stock=1)
            db.session.add_all([zero, last])
            db.session.commit()
            zero_id, last_id = zero.id, last.id
        customer = app.test_client()
        self.register(customer)
        self.assertEqual(self.create_order(customer, zero_id, 1).status_code, 409)

        # Two different customers race for the last unit; one transaction wins.
        barrier = threading.Barrier(2)
        results = []
        errors = []
        phones = ("09120000011", "09120000012")

        def worker(phone):
            client = app.test_client()
            reg = client.post(
                "/api/v1/auth/register",
                json={"name": "خریدار", "phone": phone, "password": "password123"},
            )
            if reg.status_code != 201:
                errors.append(("register", reg.status_code, reg.get_json()))
                return
            try:
                barrier.wait(timeout=5)
                response = self.create_order(client, last_id, 1)
                results.append(response.status_code)
            except Exception as exc:  # pragma: no cover - diagnostic
                errors.append(repr(exc))

        threads = [threading.Thread(target=worker, args=(phone,)) for phone in phones]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [201, 409])
        with app.app_context():
            self.assertEqual(db.session.get(Product, last_id).stock, 0)
            self.assertEqual(Order.query.count(), 1)
            self.assertEqual(OrderItem.query.count(), 1)


class StoreSettingsAndOrderTests(ShopAdminTestBase):
    def test_settings_admin_validation_min_order_and_snapshot(self):
        with app.app_context():
            product = Product(name="محصول", price=30000, stock=10)
            db.session.add(product)
            db.session.commit()
            product_id = product.id

        client, token, _ = self.admin_form("/admin/store_settings/edit/?id=1")
        response = client.post(
            "/admin/store_settings/edit/?id=1",
            headers=self.AUTH,
            data={
                "csrf_token": token,
                "shipping_fee": "45000",
                "min_order_amount": "60000",
                "support_phone": "021-12345678",
            },
        )
        self.assertEqual(response.status_code, 302)
        settings = app.test_client().get("/api/v1/settings").get_json()
        self.assertEqual(
            settings,
            {
                "shipping_fee": 45000,
                "min_order_amount": 60000,
                "support_phone": "021-12345678",
            },
        )

        bad_values = ("-1", "abc", "10.5")
        for bad in bad_values:
            client, token, _ = self.admin_form(
                "/admin/store_settings/edit/?id=1"
            )
            bad_response = client.post(
                "/admin/store_settings/edit/?id=1",
                headers=self.AUTH,
                data={
                    "csrf_token": token,
                    "shipping_fee": bad,
                    "min_order_amount": "0",
                    "support_phone": "x",
                },
            )
            self.assertEqual(bad_response.status_code, 200, bad)
        with app.app_context():
            current = db.session.get(StoreSetting, 1)
            self.assertEqual(current.shipping_fee, 45000)
            self.assertEqual(current.min_order_amount, 60000)

        customer = app.test_client()
        self.register(customer)
        quote = customer.post(
            "/api/v1/cart/quote",
            json={"items": [{"product_id": product_id, "quantity": 1}]},
        )
        self.assertEqual(quote.status_code, 400)
        self.assertEqual(quote.get_json()["min_order_amount"], 60000)
        self.assertEqual(self.create_order(customer, product_id, 1).status_code, 400)

        ok_response = self.create_order(customer, product_id, 2)
        self.assertEqual(ok_response.status_code, 201)
        order_data = ok_response.get_json()
        self.assertEqual(order_data["subtotal"], 60000)
        self.assertEqual(order_data["shipping_fee"], 45000)
        self.assertEqual(order_data["total"], 105000)
        order_id = order_data["order_id"]

        with mock.patch(
            "zarinpal.request_payment",
            return_value={"code": 100, "authority": "S000000000000000000000000000000000000000010"},
        ) as request_mock:
            start = customer.post("/api/v1/payments", json={"order_id": order_id})
        self.assertEqual(start.status_code, 201)
        self.assertEqual(start.get_json()["amount_rial"], 1050000)
        self.assertEqual(request_mock.call_args.kwargs["amount_rial"], 1050000)

        # Change settings: existing order and pending payment must not change.
        client, token, _ = self.admin_form("/admin/store_settings/edit/?id=1")
        response = client.post(
            "/admin/store_settings/edit/?id=1",
            headers=self.AUTH,
            data={
                "csrf_token": token,
                "shipping_fee": "10000",
                "min_order_amount": "0",
                "support_phone": "021-0",
            },
        )
        self.assertEqual(response.status_code, 302)
        with app.app_context():
            order = db.session.get(Order, order_id)
            payment = Payment.query.one()
            self.assertEqual(order.shipping_fee, 45000)
            self.assertEqual(order.total, 105000)
            self.assertEqual(payment.amount_rial, 1050000)
        again = customer.post("/api/v1/payments", json={"order_id": order_id})
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.get_json()["amount_rial"], 1050000)
        new_quote = customer.post(
            "/api/v1/cart/quote",
            json={"items": [{"product_id": product_id, "quantity": 1}]},
        )
        self.assertEqual(new_quote.status_code, 200)
        self.assertEqual(new_quote.get_json()["shipping_fee"], 10000)
        self.assertEqual(new_quote.get_json()["total"], 40000)

    def test_zero_total_and_out_of_gateway_range_do_not_call_gateway(self):
        with app.app_context():
            free_product = Product(
                name="رایگان", price=10000, stock=5, discount_percent=100
            )
            tiny_product = Product(name="کم", price=50, stock=5)
            db.session.add_all([free_product, tiny_product])
            db.session.commit()
            free_id, tiny_id = free_product.id, tiny_product.id
        customer = app.test_client()
        self.register(customer)
        # 100% discount with shipping fee 30000 -> total is shipping only, valid payment.
        order = self.create_order(customer, free_id, 1)
        self.assertEqual(order.status_code, 201)
        self.assertEqual(order.get_json()["subtotal"], 0)
        self.assertEqual(order.get_json()["total"], 30000)

        # Free order with zero shipping is rejected clearly, never marked paid.
        with app.app_context():
            setting = db.session.get(StoreSetting, 1)
            setting.shipping_fee = 0
            db.session.commit()
        zero_order = self.create_order(customer, free_id, 1)
        self.assertEqual(zero_order.status_code, 400)
        self.assertIn("صفر", zero_order.get_json()["error"])
        with app.app_context():
            self.assertEqual(Order.query.count(), 1)

        # Below gateway minimum (50 Toman = 500 Rial) fails before creating Payment.
        tiny_order = self.create_order(customer, tiny_id, 1)
        self.assertEqual(tiny_order.status_code, 201)
        tiny_order_id = tiny_order.get_json()["order_id"]
        with mock.patch("zarinpal.request_payment") as request_mock:
            start = customer.post(
                "/api/v1/payments", json={"order_id": tiny_order_id}
            )
            request_mock.assert_not_called()
        self.assertEqual(start.status_code, 400)
        self.assertIn("محدوده", start.get_json()["error"])
        with app.app_context():
            self.assertEqual(Payment.query.count(), 0)
            self.assertEqual(db.session.get(Order, tiny_order_id).status, "pending")

    def test_shipping_transitions_tracking_and_unpaid_rejection(self):
        with app.app_context():
            product = Product(name="محصول", price=25000, stock=5)
            db.session.add(product)
            db.session.commit()
            product_id = product.id
        customer = app.test_client()
        self.register(customer)
        order_id = self.create_order(customer, product_id, 1).get_json()["order_id"]

        client, token, html = self.admin_form(f"/admin/order/details/{order_id}")
        self.assertIn("باید پرداخت‌شده باشد", html)
        # Unpaid order cannot move to processing even with a valid admin+CSRF POST.
        response = client.post(
            f"/admin/order/shipping/{order_id}",
            headers=self.AUTH,
            data={"csrf_token": token, "action": "processing"},
        )
        self.assertEqual(response.status_code, 302)
        with app.app_context():
            order = db.session.get(Order, order_id)
            self.assertEqual(order.status, "pending")
            self.assertEqual(order.shipping_status, "unfulfilled")

        with app.app_context():
            order = db.session.get(Order, order_id)
            order.status = "paid"
            db.session.commit()

        client, token, _ = self.admin_form(f"/admin/order/details/{order_id}")
        # Direct shipped from unfulfilled is an invalid transition.
        client.post(
            f"/admin/order/shipping/{order_id}",
            headers=self.AUTH,
            data={
                "csrf_token": token,
                "action": "shipped",
                "tracking_code": "TRK-1",
            },
        )
        with app.app_context():
            order = db.session.get(Order, order_id)
            self.assertEqual(order.shipping_status, "unfulfilled")
            self.assertIsNone(order.tracking_code)

        response = client.post(
            f"/admin/order/shipping/{order_id}",
            headers=self.AUTH,
            data={"csrf_token": token, "action": "processing"},
        )
        self.assertEqual(response.status_code, 302)
        with app.app_context():
            order = db.session.get(Order, order_id)
            self.assertEqual(order.status, "paid")
            self.assertEqual(order.shipping_status, "processing")

        # Missing/blank tracking code is rejected.
        for tracking in ("", "   "):
            client.post(
                f"/admin/order/shipping/{order_id}",
                headers=self.AUTH,
                data={
                    "csrf_token": token,
                    "action": "shipped",
                    "tracking_code": tracking,
                },
            )
            with app.app_context():
                order = db.session.get(Order, order_id)
                self.assertEqual(order.shipping_status, "processing")
                self.assertIsNone(order.tracking_code)
                self.assertIsNone(order.shipped_at)

        client.post(
            f"/admin/order/shipping/{order_id}",
            headers=self.AUTH,
            data={
                "csrf_token": token,
                "action": "shipped",
                "tracking_code": "TRK-123456",
            },
        )
        with app.app_context():
            order = db.session.get(Order, order_id)
            self.assertEqual(order.status, "paid")
            self.assertEqual(order.shipping_status, "shipped")
            self.assertEqual(order.tracking_code, "TRK-123456")
            self.assertIsNotNone(order.shipped_at)

        # Further shipping transitions are rejected after shipped.
        client.post(
            f"/admin/order/shipping/{order_id}",
            headers=self.AUTH,
            data={"csrf_token": token, "action": "processing"},
        )
        with app.app_context():
            order = db.session.get(Order, order_id)
            self.assertEqual(order.status, "paid")
            self.assertEqual(order.shipping_status, "shipped")
            self.assertEqual(order.tracking_code, "TRK-123456")

    def test_order_search_filters_and_payment_admin_readonly(self):
        with app.app_context():
            product = Product(name="محصول", price=25000, stock=20)
            user = User(
                name="مشتری",
                phone="09120000001",
                password_hash="x",
            )
            db.session.add_all([product, user])
            db.session.commit()
            unshipped = Order(
                user_id=user.id,
                status="paid",
                shipping_status="unfulfilled",
                subtotal=25000,
                shipping_fee=30000,
                total=55000,
                recipient_name="اول",
                recipient_phone="09120000000",
                shipping_address="آدرس اول",
            )
            shipped = Order(
                user_id=user.id,
                status="paid",
                shipping_status="shipped",
                tracking_code="TRACK-999",
                shipped_at=app_module.utcnow(),
                subtotal=25000,
                shipping_fee=30000,
                total=55000,
                recipient_name="دوم",
                recipient_phone="09120000000",
                shipping_address="آدرس دوم",
            )
            db.session.add_all([unshipped, shipped])
            db.session.commit()
            unshipped_id, shipped_id = unshipped.id, shipped.id
            review_payment = Payment(
                order_id=unshipped_id,
                amount_rial=550000,
                status="request_unknown",
                environment="sandbox",
                merchant_id="secret-merchant-id",
                authority=None,
            )
            paid_payment = Payment(
                order_id=shipped_id,
                amount_rial=550000,
                status="paid",
                environment="sandbox",
                merchant_id="secret-merchant-id",
                authority="S-PAID-1",
                ref_id=777,
            )
            db.session.add_all([review_payment, paid_payment])
            db.session.commit()
            review_payment_id = review_payment.id

        client = app.test_client()
        search_html = client.get("/admin/order/?search=TRACK-999", headers=self.AUTH).get_data(as_text=True)
        self.assertIn(f"/admin/order/details/{shipped_id}", search_html)
        self.assertNotIn(f"/admin/order/details/{unshipped_id}", search_html)
        id_search = client.get(f"/admin/order/?search={unshipped_id}", headers=self.AUTH).get_data(as_text=True)
        self.assertIn(f"/admin/order/details/{unshipped_id}", id_search)
        unshipped_html = client.get("/admin/order/?flt0_0=1", headers=self.AUTH).get_data(as_text=True)
        self.assertIn(f"/admin/order/details/{unshipped_id}", unshipped_html)
        self.assertNotIn(f"/admin/order/details/{shipped_id}", unshipped_html)

        payment_html = client.get("/admin/payment/", headers=self.AUTH).get_data(as_text=True)
        self.assertIn("550,000 ریال", payment_html)
        self.assertIn(f"/admin/order/details/{unshipped_id}", payment_html)
        self.assertIn("777", payment_html)
        self.assertNotIn("secret-merchant-id", payment_html)
        review_html = client.get("/admin/payment/?flt0_0=1", headers=self.AUTH).get_data(as_text=True)
        self.assertIn("request_unknown", review_html)
        self.assertNotIn("S-PAID-1", review_html)

        # Direct admin requests cannot mutate payment financial fields or delete attempts.
        client, token, _ = self.admin_form("/admin/payment/")
        edit_get = client.get("/admin/payment/edit/?id=1", headers=self.AUTH)
        self.assertEqual(edit_get.status_code, 302)
        edit_post = client.post(
            "/admin/payment/edit/?id=1",
            headers=self.AUTH,
            data={
                "csrf_token": token,
                "status": "paid",
                "amount_rial": "1",
                "ref_id": "1",
            },
        )
        self.assertEqual(edit_post.status_code, 302)
        delete_post = client.post(
            "/admin/payment/delete/?id=1",
            headers=self.AUTH,
            data={"csrf_token": token},
        )
        self.assertEqual(delete_post.status_code, 302)
        with app.app_context():
            payment = db.session.get(Payment, review_payment_id)
            self.assertIsNotNone(payment)
            self.assertEqual(payment.status, "request_unknown")
            self.assertEqual(payment.amount_rial, 550000)
            self.assertIsNone(payment.ref_id)
            order = db.session.get(Order, unshipped_id)
            self.assertEqual(order.status, "paid")
            self.assertEqual(order.total, 55000)

        # Order edit direct POST is ignored as well.
        client, order_token, _ = self.admin_form(
            f"/admin/order/details/{unshipped_id}"
        )
        order_edit = client.post(
            f"/admin/order/edit/?id={unshipped_id}",
            headers=self.AUTH,
            data={
                "csrf_token": order_token,
                "status": "pending",
                "total": "1",
                "subtotal": "1",
                "shipping_fee": "0",
                "shipping_status": "processing",
            },
        )
        self.assertEqual(order_edit.status_code, 302)
        with app.app_context():
            order = db.session.get(Order, unshipped_id)
            self.assertEqual(order.status, "paid")
            self.assertEqual(order.total, 55000)
            self.assertEqual(order.shipping_status, "unfulfilled")

    def test_admin_access_csrf_and_secret_absence(self):
        anon = app.test_client()
        self.assertEqual(anon.get("/admin/").status_code, 401)
        self.assertEqual(anon.get("/admin/order/details/1").status_code, 401)
        self.assertEqual(
            anon.post("/admin/order/shipping/1", data={"action": "processing"}).status_code,
            401,
        )
        wrong = {
            "Authorization": "Basic "
            + base64.b64encode(b"admin:wrong").decode()
        }
        self.assertEqual(anon.get("/admin/", headers=wrong).status_code, 401)

        client, token, _ = self.admin_form("/admin/product/new/")
        no_csrf = client.post(
            "/admin/product/new/",
            headers=self.AUTH,
            data={"name": "x", "price": "1000", "stock": "1"},
        )
        self.assertEqual(no_csrf.status_code, 400)
        bad_csrf = client.post(
            "/admin/product/new/",
            headers=self.AUTH,
            data={"csrf_token": "invalid", "name": "x", "price": "1000", "stock": "1"},
        )
        self.assertEqual(bad_csrf.status_code, 400)
        with app.app_context():
            self.assertEqual(Product.query.count(), 0)

        admin_html = client.get("/admin/", headers=self.AUTH).get_data(as_text=True)
        self.assertNotIn("test-admin-password", admin_html)
        self.assertNotIn("ZARINPAL_MERCHANT_ID", admin_html)


class EndToEndAdminShopTests(ShopAdminTestBase):
    def test_admin_product_order_payment_shipping_and_price_snapshot(self):
        png = self.png_bytes((30, 160, 90))
        _, _, created = self.create_product_via_admin(
            image_bytes=png,
            filename="snack.png",
            name="اسنک ویژه",
            description="با تخفیف",
            price="80000",
            discount_percent="15",
            stock="5",
            low_stock_threshold="2",
            category="اسنک",
            weight_grams="150",
        )
        self.assertEqual(created.status_code, 302)
        with app.app_context():
            product = Product.query.one()
            product_id = product.id
            image_url = product.image_url
        self.assertTrue(
            app.test_client().get(image_url).status_code == 200
        )

        customer = app.test_client()
        self.register(customer)
        order_response = self.create_order(customer, product_id, 1)
        self.assertEqual(order_response.status_code, 201)
        order_data = order_response.get_json()
        order_id = order_data["order_id"]
        self.assertEqual(order_data["subtotal"], 68000)  # 80000 with 15% = 68000
        self.assertEqual(order_data["discount_total"], 12000)
        self.assertEqual(order_data["shipping_fee"], 30000)
        self.assertEqual(order_data["total"], 98000)
        with app.app_context():
            self.assertEqual(db.session.get(Product, product_id).stock, 4)
            item = OrderItem.query.one()
            self.assertEqual(item.base_unit_price, 80000)
            self.assertEqual(item.discount_percent, 15)
            self.assertEqual(item.unit_price, 68000)
            self.assertEqual(item.line_total, 68000)

        authority = "S000000000000000000000000000000000000000020"
        with mock.patch(
            "zarinpal.request_payment",
            return_value={"code": 100, "authority": authority},
        ) as request_mock:
            start = customer.post("/api/v1/payments", json={"order_id": order_id})
        self.assertEqual(start.status_code, 201, start.get_json())
        self.assertEqual(start.get_json()["amount_rial"], 980000)
        self.assertEqual(request_mock.call_args.kwargs["amount_rial"], 980000)

        with mock.patch(
            "zarinpal.verify_payment",
            return_value={"code": 100, "ref_id": 555666},
        ) as verify_mock:
            callback = app.test_client().get(
                "/api/v1/payments/zarinpal/callback",
                query_string={"Authority": authority, "Status": "OK"},
            )
        self.assertEqual(callback.status_code, 200)
        self.assertEqual(callback.get_json(), {"status": "paid"})
        verify_args = verify_mock.call_args.args
        self.assertEqual(verify_args[2], 980000)
        with app.app_context():
            order = db.session.get(Order, order_id)
            payment = Payment.query.one()
            self.assertEqual(order.status, "paid")
            self.assertEqual(order.shipping_status, "unfulfilled")
            self.assertEqual(payment.status, "paid")
            self.assertEqual(payment.ref_id, 555666)
            self.assertEqual(payment.amount_rial, 980000)
        owner_status = customer.get(f"/api/v1/orders/{order_id}/payment")
        self.assertEqual(owner_status.get_json()["payment"]["ref_id"], 555666)
        self.assertEqual(owner_status.get_json()["order_status"], "paid")

        # Admin ships after payment.
        client, token, _ = self.admin_form(f"/admin/order/details/{order_id}")
        client.post(
            f"/admin/order/shipping/{order_id}",
            headers=self.AUTH,
            data={"csrf_token": token, "action": "processing"},
        )
        missing_tracking = client.post(
            f"/admin/order/shipping/{order_id}",
            headers=self.AUTH,
            data={"csrf_token": token, "action": "shipped", "tracking_code": ""},
        )
        self.assertEqual(missing_tracking.status_code, 302)
        with app.app_context():
            self.assertEqual(
                db.session.get(Order, order_id).shipping_status, "processing"
            )
        client.post(
            f"/admin/order/shipping/{order_id}",
            headers=self.AUTH,
            data={
                "csrf_token": token,
                "action": "shipped",
                "tracking_code": "E2E-TRACK-1",
            },
        )
        with app.app_context():
            order = db.session.get(Order, order_id)
            self.assertEqual(order.shipping_status, "shipped")
            self.assertEqual(order.tracking_code, "E2E-TRACK-1")
            self.assertIsNotNone(order.shipped_at)

        # A second pending payment is created before settings/price changes.
        second_order_response = self.create_order(customer, product_id, 1)
        self.assertEqual(second_order_response.status_code, 201)
        second_order_id = second_order_response.get_json()["order_id"]
        second_authority = "S000000000000000000000000000000000000000021"
        with mock.patch(
            "zarinpal.request_payment",
            return_value={"code": 100, "authority": second_authority},
        ):
            second_payment = customer.post(
                "/api/v1/payments", json={"order_id": second_order_id}
            )
        self.assertEqual(second_payment.status_code, 201)
        self.assertEqual(second_payment.get_json()["amount_rial"], 980000)

        # Subsequent admin changes must not alter recorded order/payment amounts.
        _, _, edited = self.edit_product_via_admin(
            product_id, price="120000", discount_percent="0"
        )
        self.assertEqual(edited.status_code, 302)
        settings_client, settings_token, _ = self.admin_form(
            "/admin/store_settings/edit/?id=1"
        )
        settings_response = settings_client.post(
            "/admin/store_settings/edit/?id=1",
            headers=self.AUTH,
            data={
                "csrf_token": settings_token,
                "shipping_fee": "50000",
                "min_order_amount": "100000",
                "support_phone": "021-5555",
            },
        )
        self.assertEqual(settings_response.status_code, 302)

        with app.app_context():
            old_order = db.session.get(Order, order_id)
            pending_order = db.session.get(Order, second_order_id)
            item = OrderItem.query.filter_by(order_id=order_id).one()
            self.assertEqual(old_order.total, 98000)
            self.assertEqual(old_order.shipping_fee, 30000)
            self.assertEqual(pending_order.total, 98000)
            self.assertEqual(item.unit_price, 68000)
            self.assertEqual(item.base_unit_price, 80000)
            self.assertEqual(item.discount_percent, 15)
            payment_rows = Payment.query.order_by(Payment.id).all()
            self.assertEqual([p.amount_rial for p in payment_rows], [980000, 980000])
            self.assertEqual(
                db.session.get(Product, product_id).effective_price
                if hasattr(db.session.get(Product, product_id), "effective_price")
                else effective_unit_price(120000, 0),
                120000,
            )

        again = customer.post(
            "/api/v1/payments", json={"order_id": second_order_id}
        )
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.get_json()["amount_rial"], 980000)

        quote = customer.post(
            "/api/v1/cart/quote",
            json={"items": [{"product_id": product_id, "quantity": 1}]},
        )
        self.assertEqual(quote.status_code, 200)
        self.assertEqual(quote.get_json()["subtotal"], 120000)
        self.assertEqual(quote.get_json()["shipping_fee"], 50000)
        self.assertEqual(quote.get_json()["total"], 170000)
        new_order = self.create_order(customer, product_id, 1)
        self.assertEqual(new_order.status_code, 201)
        self.assertEqual(new_order.get_json()["total"], 170000)


if __name__ == "__main__":
    unittest.main()
