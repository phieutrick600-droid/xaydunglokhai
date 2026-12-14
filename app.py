import traceback
from firebase_admin import auth
from firebase_config import initialize_firebase
from functools import wraps
from flask import Flask, render_template, request, jsonify, session, redirect, url_for
import psycopg2
from psycopg2.extras import RealDictCursor
import os

from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__)

app.secret_key = os.environ.get("SECRET_KEY")

if not app.secret_key:
    raise RuntimeError("Chua cau hinh SECRET_KEY")

# Render tu dat bien RENDER=true. Khi chay tren Render (https):
#  - tin header X-Forwarded-* cua proxy de Flask biet trang dang dung https
#  - chi gui cookie dang nhap qua https
IS_PRODUCTION = os.environ.get("RENDER") == "true"

if IS_PRODUCTION:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_PRODUCTION,
)

# Cho phep lech gio toi da 60 giay giua may tinh va may chu Google
# (tranh loi "Token used too early" khi dong ho Windows bi cham).
FIREBASE_CLOCK_SKEW_SECONDS = 60

DB_URL = os.environ.get("DATABASE_URL")

if not DB_URL:
    raise RuntimeError("Chua cau hinh DATABASE_URL")


def get_db():
    # Sử dụng RealDictCursor để kết quả trả về có dạng dict giống như sqlite3.Row
    conn = psycopg2.connect(DB_URL, cursor_factory=RealDictCursor)
    return conn


def init_db():
    if not DB_URL:
        print("Cảnh báo: Chưa cấu hình biến môi trường DATABASE_URL!")
        return
    try:
        conn = get_db()
        cursor = conn.cursor()

        # Bảng Công ty
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS company (
                ma_cty VARCHAR(50) PRIMARY KEY,
                ten_cty VARCHAR(255) NOT NULL,
                dia_chi TEXT,
                so_dien_thoai VARCHAR(20),
                nguoi_dai_dien VARCHAR(100)
            );
        ''')

        # Bảng Phòng ban
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS department (
                ma_pb VARCHAR(50) PRIMARY KEY,
                ten_pb VARCHAR(255) NOT NULL,
                ma_cty VARCHAR(50) REFERENCES company(ma_cty) ON DELETE CASCADE,
                truong_phong VARCHAR(100),
                so_nhan_su INTEGER
            );
        ''')

        # Bảng Công trình
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS project (
                ma_ct VARCHAR(50) PRIMARY KEY,
                ten_ct VARCHAR(255) NOT NULL,
                dia_diem TEXT,
                chu_dau_tu VARCHAR(255),
                trang_thai VARCHAR(100),
                ma_cty VARCHAR(50)
            );
        ''')

        # Giữ cột ma_cty cũ để tương thích, nhưng bỏ FK cũ để xóa một công ty
        # không xóa cả công trình đang được nhiều công ty cùng liên kết.
        cursor.execute('ALTER TABLE project DROP CONSTRAINT IF EXISTS project_ma_cty_fkey;')

        # Bảng trung gian: một công ty có thể tham gia nhiều công trình
        # và một công trình có thể liên kết với nhiều công ty.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS company_project (
                ma_cty VARCHAR(50) NOT NULL
                    REFERENCES company(ma_cty) ON DELETE CASCADE,
                ma_ct VARCHAR(50) NOT NULL
                    REFERENCES project(ma_ct) ON DELETE CASCADE,
                vai_tro VARCHAR(100),
                PRIMARY KEY (ma_cty, ma_ct)
            );
        ''')

        # Chuyển liên kết cũ từ project.ma_cty sang bảng trung gian.
        # Có thể chạy lặp lại an toàn khi ứng dụng khởi động.
        cursor.execute('''
            INSERT INTO company_project (ma_cty, ma_ct)
            SELECT ma_cty, ma_ct
            FROM project
            WHERE ma_cty IS NOT NULL
            ON CONFLICT (ma_cty, ma_ct) DO NOTHING;
        ''')

        # Bảng trung gian: phòng ban tham gia công trình.
        # Nhân viên chỉ xem được công trình mà phòng ban của mình tham gia.
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS department_project (
                ma_pb VARCHAR(50) NOT NULL
                    REFERENCES department(ma_pb) ON DELETE CASCADE,
                ma_ct VARCHAR(50) NOT NULL
                    REFERENCES project(ma_ct) ON DELETE CASCADE,
                PRIMARY KEY (ma_pb, ma_ct)
            );
        ''')

        # Bảng Hạng mục
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS item (
                ma_hm VARCHAR(50) PRIMARY KEY,
                ten_hm VARCHAR(255) NOT NULL,
                ma_ct VARCHAR(50) REFERENCES project(ma_ct) ON DELETE CASCADE,
                kinh_phi NUMERIC(15, 2),
                tien_do VARCHAR(100)
            );
        ''')

        conn.commit()
        cursor.close()
        conn.close()
        print("Khởi tạo PostgreSQL Database thành công!")
    except Exception as e:
        print("Lỗi khởi tạo Database:", e)


init_db()

# ==========================================
# KIEM TRA QUYEN ADMIN
# ==========================================

def admin_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):

        if "user_id" not in session:
            return jsonify({
                "success": False,
                "message": "Vui long dang nhap"
            }), 401

        if session.get("role") != "admin":
            return jsonify({
                "success": False,
                "message": "Ban khong co quyen truy cap"
            }), 403

        return func(*args, **kwargs)

    return wrapper


# ==========================================
# KIEM TRA DANG NHAP / VAI TRO CHUNG
# ==========================================

def roles_required(*allowed_roles):
    """Chi cho phep cac vai tro trong allowed_roles goi API.
    Goi khong tham so = chi can dang nhap."""
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            if "user_id" not in session:
                return jsonify({
                    "success": False,
                    "message": "Vui long dang nhap"
                }), 401

            if allowed_roles and session.get("role") not in allowed_roles:
                return jsonify({
                    "success": False,
                    "message": "Ban khong co quyen thuc hien thao tac nay"
                }), 403

            return func(*args, **kwargs)
        return wrapper
    return decorator


def project_scope(column="p.ma_ct"):
    """Tra ve (dieu_kien_sql, tham_so) gioi han cac cong trinh
    nguoi dung dang dang nhap duoc xem:
      - admin, chairman: tat ca
      - director: cong trinh cong ty minh tham gia (company_project)
      - employee: cong trinh phong ban minh tham gia (department_project)
    """
    role = session.get("role")

    if role in ("admin", "chairman"):
        return "TRUE", []

    if role == "director":
        company_id = session.get("company_id")
        if not company_id:
            return "FALSE", []
        return (
            f"{column} IN (SELECT ma_ct FROM company_project WHERE ma_cty = %s)",
            [company_id]
        )

    if role == "employee":
        department_id = session.get("department_id")
        if not department_id:
            return "FALSE", []
        return (
            f"{column} IN (SELECT ma_ct FROM department_project WHERE ma_pb = %s)",
            [department_id]
        )

    return "FALSE", []


def to_number_or_none(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None

# ==========================================
# API QUAN LY NGUOI DUNG - CHI ADMIN
# ==========================================

@app.route('/api/admin/users', methods=['GET'])
@admin_required
def admin_get_users():
    conn = get_db()

    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    u.id,
                    u.email,
                    u.full_name,
                    u.role,
                    u.status,
                    u.company_id,
                    c.ten_cty AS company_name,
                    u.department_id,
                    d.ten_pb AS department_name,
                    u.created_at
                FROM users u
                LEFT JOIN company c
                    ON u.company_id = c.ma_cty
                LEFT JOIN department d
                    ON u.department_id = d.ma_pb
                ORDER BY
                    CASE
                        WHEN u.status = 'pending' THEN 0
                        ELSE 1
                    END,
                    u.created_at DESC;
            """)

            users = cur.fetchall()

        return jsonify({
            "success": True,
            "users": [
                {
                    "id": u["id"],
                    "email": u["email"],
                    "full_name": u["full_name"],
                    "role": u["role"],
                    "status": u["status"],
                    "company_id": u["company_id"],
                    "company_name": u["company_name"],
                    "department_id": u["department_id"],
                    "department_name": u["department_name"],
                    "created_at": (
                        u["created_at"].isoformat()
                        if u["created_at"] else None
                    )
                }
                for u in users
            ]
        })

    except Exception:
        traceback.print_exc()
        return jsonify({
            "success": False,
            "message": "Khong the lay danh sach nguoi dung"
        }), 500

    finally:
        conn.close()

# ==========================================
# API LAY DANH SACH CONG TY VA PHONG BAN
# CHI ADMIN
# ==========================================

@app.route('/api/admin/organizations', methods=['GET'])
@admin_required
def admin_get_organizations():
    conn = get_db()

    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT ma_cty, ten_cty
                FROM company
                ORDER BY ma_cty
            """)
            companies = cur.fetchall()

            cur.execute("""
                SELECT ma_pb, ten_pb, ma_cty
                FROM department
                ORDER BY ma_cty, ma_pb
            """)
            departments = cur.fetchall()

        return jsonify({
            "success": True,
            "companies": [
                {
                    "ma_cty": c["ma_cty"],
                    "ten_cty": c["ten_cty"]
                }
                for c in companies
            ],
            "departments": [
                {
                    "ma_pb": d["ma_pb"],
                    "ten_pb": d["ten_pb"],
                    "ma_cty": d["ma_cty"]
                }
                for d in departments
            ]
        })

    except Exception:
        traceback.print_exc()
        return jsonify({
            "success": False,
            "message": "Khong the lay danh sach cong ty va phong ban"
        }), 500

    finally:
        conn.close()

# ==========================================
# API DUYET TAI KHOAN VA PHAN QUYEN
# CHI ADMIN
# ==========================================

@app.route('/api/admin/users/<int:user_id>/approve', methods=['POST'])
@admin_required
def admin_approve_user(user_id):
    data = request.get_json(silent=True) or {}

    role = data.get("role")
    company_id = data.get("company_id")
    department_id = data.get("department_id")

    allowed_roles = ("chairman", "director", "employee")

    if role not in allowed_roles:
        return jsonify({
            "success": False,
            "message": "Vai tro khong hop le"
        }), 400

    if role == "chairman":
        company_id = None
        department_id = None

    elif role == "director":
        if not company_id:
            return jsonify({
                "success": False,
                "message": "Giam doc phai duoc gan cong ty"
            }), 400
        department_id = None

    elif role == "employee":
        if not company_id or not department_id:
            return jsonify({
                "success": False,
                "message": "Nhan vien phai duoc gan cong ty va phong ban"
            }), 400

    conn = get_db()

    try:
        with conn.cursor() as cur:

            # Kiem tra tai khoan
            cur.execute("""
                SELECT id, status
                FROM users
                WHERE id = %s
                FOR UPDATE
            """, (user_id,))

            user = cur.fetchone()

            if not user:
                return jsonify({
                    "success": False,
                    "message": "Khong tim thay tai khoan"
                }), 404

            if user["status"] != "pending":
                return jsonify({
                    "success": False,
                    "message": "Tai khoan khong o trang thai cho duyet"
                }), 400

            # Kiem tra cong ty
            if company_id:
                cur.execute("""
                    SELECT ma_cty
                    FROM company
                    WHERE ma_cty = %s
                """, (company_id,))

                if not cur.fetchone():
                    return jsonify({
                        "success": False,
                        "message": "Cong ty khong ton tai"
                    }), 400

            # Kiem tra phong ban thuoc cong ty
            if department_id:
                cur.execute("""
                    SELECT ma_pb
                    FROM department
                    WHERE ma_pb = %s AND ma_cty = %s
                """, (department_id, company_id))

                if not cur.fetchone():
                    return jsonify({
                        "success": False,
                        "message": "Phong ban khong thuoc cong ty da chon"
                    }), 400

            # Cap nhat quyen
            cur.execute("""
                UPDATE users
                SET role = %s,
                    company_id = %s,
                    department_id = %s,
                    status = 'active'
                WHERE id = %s
            """, (role, company_id, department_id, user_id))

        conn.commit()

        return jsonify({
            "success": True,
            "message": "Duyet tai khoan va phan quyen thanh cong"
        })

    except Exception:
        conn.rollback()
        traceback.print_exc()

        return jsonify({
            "success": False,
            "message": "Khong the duyet tai khoan"
        }), 500

    finally:
        conn.close()

# ==========================================
# API TU CHOI TAI KHOAN
# CHI ADMIN
# ==========================================

@app.route('/api/admin/users/<int:user_id>/reject', methods=['POST'])
@admin_required
def admin_reject_user(user_id):
    conn = get_db()

    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE users
                SET status = 'suspended'
                WHERE id = %s
                  AND status = 'pending'
                RETURNING id
            """, (user_id,))

            rejected_user = cur.fetchone()

            if not rejected_user:
                return jsonify({
                    "success": False,
                    "message": "Khong tim thay tai khoan cho duyet"
                }), 404

        conn.commit()

        return jsonify({
            "success": True,
            "message": "Da tu choi tai khoan"
        })

    except Exception:
        conn.rollback()
        traceback.print_exc()

        return jsonify({
            "success": False,
            "message": "Khong the tu choi tai khoan"
        }), 500

    finally:
        conn.close()


# ==========================================
# API DUYET VA PHAN QUYEN NGUOI DUNG
# ==========================================

@app.route('/api/admin/users/<int:user_id>', methods=['PUT'])
@admin_required
def admin_update_user(user_id):
    data = request.get_json(silent=True) or {}

    role = data.get("role")
    status = data.get("status")
    company_id = data.get("company_id") or None
    department_id = data.get("department_id") or None

    allowed_roles = {"admin", "chairman", "director", "employee"}
    allowed_statuses = {"pending", "active", "suspended"}

    if role not in allowed_roles:
        return jsonify({
            "success": False,
            "message": "Vai tro khong hop le"
        }), 400

    if status not in allowed_statuses:
        return jsonify({
            "success": False,
            "message": "Trang thai khong hop le"
        }), 400

    # Kiem tra yeu cau cong ty va phong ban
    if role == "director" and not company_id:
        return jsonify({
            "success": False,
            "message": "Giam doc phai duoc gan cong ty"
        }), 400

    if role == "employee":
        if not company_id or not department_id:
            return jsonify({
                "success": False,
                "message": "Nhan vien phai duoc gan cong ty va phong ban"
            }), 400

    if role in {"admin", "chairman"}:
        company_id = None
        department_id = None

    conn = get_db()

    try:
        with conn.cursor() as cur:

            # Kiem tra tai khoan ton tai
            cur.execute("""
                SELECT id, role
                FROM users
                WHERE id = %s
                FOR UPDATE
            """, (user_id,))

            target_user = cur.fetchone()

            if not target_user:
                return jsonify({
                    "success": False,
                    "message": "Khong tim thay tai khoan"
                }), 404

            # Khong cho Admin tu ha quyen chinh minh
            if user_id == session["user_id"]:
                return jsonify({
                    "success": False,
                    "message": "Khong the thay doi quyen tai khoan dang dang nhap"
                }), 400

            # Kiem tra cong ty ton tai
            if company_id:
                cur.execute("""
                    SELECT ma_cty
                    FROM company
                    WHERE ma_cty = %s
                """, (company_id,))

                if not cur.fetchone():
                    return jsonify({
                        "success": False,
                        "message": "Cong ty khong ton tai"
                    }), 400

            # Kiem tra phong ban thuoc dung cong ty
            if department_id:
                cur.execute("""
                    SELECT ma_pb
                    FROM department
                    WHERE ma_pb = %s
                      AND ma_cty = %s
                """, (department_id, company_id))

                if not cur.fetchone():
                    return jsonify({
                        "success": False,
                        "message": "Phong ban khong thuoc cong ty da chon"
                    }), 400

            # Cap nhat tai khoan
            cur.execute("""
                UPDATE users
                SET role = %s,
                    status = %s,
                    company_id = %s,
                    department_id = %s
                WHERE id = %s
            """, (
                role,
                status,
                company_id,
                department_id,
                user_id
            ))

        conn.commit()

        return jsonify({
            "success": True,
            "message": "Cap nhat tai khoan thanh cong"
        })

    except Exception:
        conn.rollback()
        traceback.print_exc()

        return jsonify({
            "success": False,
            "message": "Khong the cap nhat tai khoan"
        }), 500

    finally:
        conn.close()


# --- ROUTES AUTHENTICATION ---
@app.route('/api/register', methods=['POST'])
def api_register():
    data = request.get_json(silent=True) or {}

    id_token = data.get("idToken")
    full_name = (data.get("full_name") or "").strip()

    if not id_token or not full_name:
        return jsonify({
            "success": False,
            "message": "Thieu thong tin dang ky"
        }), 400

    try:
        firebase_app = initialize_firebase()

        decoded_token = auth.verify_id_token(
            id_token,
            app=firebase_app,
            clock_skew_seconds=FIREBASE_CLOCK_SKEW_SECONDS
        )

        firebase_uid = decoded_token["uid"]
        email = decoded_token.get("email")

        if not email:
            return jsonify({
                "success": False,
                "message": "Tai khoan Firebase khong co email"
            }), 400

        conn = get_db()

        try:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT id
                    FROM users
                    WHERE LOWER(email) = LOWER(%s)
                """, (email,))

                existing_user = cur.fetchone()

                if existing_user:
                    return jsonify({
                        "success": False,
                        "message": "Email da ton tai trong he thong"
                    }), 409

                cur.execute("""
                    INSERT INTO users (
                        firebase_uid,
                        email,
                        full_name,
                        role,
                        status
                    )
                    VALUES (%s, %s, %s, 'employee', 'pending')
                """, (firebase_uid, email, full_name))

                conn.commit()

            return jsonify({
                "success": True,
                "message": "Dang ky thanh cong. Vui long cho Admin phe duyet."
            }), 201

        finally:
            conn.close()

    except Exception as error:
        print("LOI DANG KY:")
        traceback.print_exc()

        return jsonify({
            "success": False,
            "message": "Khong the dang ky tai khoan"
        }), 500
@app.route('/login')
def login():
    return render_template('login.html')


@app.route('/set-session', methods=['POST'])
def set_session():
    data = request.get_json(silent=True) or {}
    id_token = data.get("idToken")

    if not id_token:
        return jsonify({
            "success": False,
            "message": "Thieu Firebase ID Token"
        }), 400

    try:
        # Xác minh token do Firebase cấp
        firebase_app = initialize_firebase()
        decoded_token = auth.verify_id_token(
            id_token,
            app=firebase_app,
            clock_skew_seconds=FIREBASE_CLOCK_SKEW_SECONDS
        )

        firebase_uid = decoded_token["uid"]
        email = decoded_token.get("email")

        if not email:
            return jsonify({
                "success": False,
                "message": "Tai khoan Firebase khong co email"
            }), 401

        # Kiểm tra hồ sơ người dùng trong PostgreSQL
        conn = get_db()

        try:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT id, firebase_uid, email, full_name,
                           role, company_id, department_id, status
                    FROM users
                    WHERE firebase_uid = %s OR LOWER(email) = LOWER(%s)
                    LIMIT 1;
                """, (firebase_uid, email))

                user = cur.fetchone()

                if not user:
                    return jsonify({
                        "success": False,
                        "message": "Tai khoan chua duoc dang ky trong he thong"
                    }), 403

                if user["status"] != "active":
                    return jsonify({
                        "success": False,
                        "message": "Tai khoan chua duoc Admin phe duyet hoac da bi khoa"
                    }), 403

                # Nếu hồ sơ chưa được liên kết Firebase UID thì liên kết
                if user["firebase_uid"] is None:
                    cur.execute("""
                        UPDATE users
                        SET firebase_uid = %s
                        WHERE id = %s;
                    """, (firebase_uid, user["id"]))

                    conn.commit()

                elif user["firebase_uid"] != firebase_uid:
                    return jsonify({
                        "success": False,
                        "message": "Tai khoan Firebase khong khop"
                    }), 403

                # Tạo phiên đăng nhập
                session.clear()
                session["user_id"] = user["id"]
                session["firebase_uid"] = firebase_uid
                session["user"] = user["email"]
                session["full_name"] = user["full_name"]
                session["role"] = user["role"]
                session["company_id"] = user["company_id"]
                session["department_id"] = user["department_id"]

                return jsonify({
                    "success": True,
                    "message": "Dang nhap thanh cong"
                })

        finally:
            conn.close()

    except Exception as error:
        print("Loi xac thuc Firebase:", error)

        session.clear()

        return jsonify({
            "success": False,
            "message": "Khong the xac thuc tai khoan"
        }), 401


@app.route('/')
def index():
    if 'user' not in session:
        return redirect(url_for('login'))
    user_fullname = session.get('full_name') or session.get('user', 'Tài khoản')
    return render_template('index.html', user_fullname=user_fullname)


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))


# ==========================================
# API CONG TY
#   GET : admin, chairman xem tat ca;
#         director, employee chi xem cong ty cua minh
#   POST: chi admin
# ==========================================
@app.route('/api/company', methods=['GET', 'POST'])
@roles_required()
def api_company():
    role = session.get('role')

    if request.method == 'POST':
        if role != 'admin':
            return jsonify({
                'success': False,
                'message': 'Bạn không có quyền thêm hoặc sửa công ty'
            }), 403

        data = request.get_json(silent=True) or {}

        if not data.get('ma_cty') or not data.get('ten_cty'):
            return jsonify({
                'success': False,
                'message': 'Thiếu mã hoặc tên công ty'
            }), 400

        conn = get_db()
        try:
            with conn.cursor() as cur:
                cur.execute('''
                    INSERT INTO company (ma_cty, ten_cty, dia_chi, so_dien_thoai, nguoi_dai_dien)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (ma_cty) DO UPDATE SET
                        ten_cty = EXCLUDED.ten_cty,
                        dia_chi = EXCLUDED.dia_chi,
                        so_dien_thoai = EXCLUDED.so_dien_thoai,
                        nguoi_dai_dien = EXCLUDED.nguoi_dai_dien;
                ''', (data.get('ma_cty'), data.get('ten_cty'), data.get('dia_chi'),
                      data.get('so_dien_thoai'), data.get('nguoi_dai_dien')))
            conn.commit()
            return jsonify({'success': True})
        except Exception:
            conn.rollback()
            traceback.print_exc()
            return jsonify({
                'success': False,
                'message': 'Không thể lưu công ty'
            }), 500
        finally:
            conn.close()

    conn = get_db()
    try:
        with conn.cursor() as cur:
            if role in ('admin', 'chairman'):
                cur.execute('SELECT * FROM company ORDER BY ma_cty;')
            else:
                company_id = session.get('company_id')
                if not company_id:
                    return jsonify([])
                cur.execute('SELECT * FROM company WHERE ma_cty = %s;', (company_id,))
            return jsonify(cur.fetchall())
    except Exception:
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': 'Không thể tải danh sách công ty'
        }), 500
    finally:
        conn.close()


@app.route('/api/company/<ma_cty>', methods=['DELETE'])
@admin_required
def del_company(ma_cty):
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute('DELETE FROM company WHERE ma_cty = %s;', (ma_cty,))
        conn.commit()
        return jsonify({'success': True})
    except Exception:
        conn.rollback()
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': 'Không thể xóa công ty'
        }), 500
    finally:
        conn.close()



# --- API PHÒNG BAN ---
@app.route('/api/department', methods=['GET', 'POST'])
def api_department():

    # Kiểm tra đăng nhập
    if 'user_id' not in session:
        return jsonify({
            'success': False,
            'message': 'Vui lòng đăng nhập'
        }), 401

    role = session.get('role')

    # =========================
    # POST: CHỈ ADMIN ĐƯỢC THÊM/SỬA
    # =========================
    if request.method == 'POST':

        if role != 'admin':
            return jsonify({
                'success': False,
                'message': 'Bạn không có quyền thêm hoặc sửa phòng ban'
            }), 403

        data = request.get_json(silent=True) or {}
        conn = get_db()

        try:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO department
                    (ma_pb, ten_pb, ma_cty, truong_phong, so_nhan_su)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (ma_pb) DO UPDATE SET
                        ten_pb = EXCLUDED.ten_pb,
                        ma_cty = EXCLUDED.ma_cty,
                        truong_phong = EXCLUDED.truong_phong,
                        so_nhan_su = EXCLUDED.so_nhan_su;
                """, (
                    data.get('ma_pb'),
                    data.get('ten_pb'),
                    data.get('ma_cty') or None,
                    data.get('truong_phong'),
                    data.get('so_nhan_su') or None
                ))

            conn.commit()

            return jsonify({'success': True})

        except Exception:
            conn.rollback()
            traceback.print_exc()
            return jsonify({
                'success': False,
                'message': 'Không thể lưu phòng ban'
            }), 500

        finally:
            conn.close()

    # =========================
    # GET: LỌC THEO VAI TRÒ
    # =========================
    conn = get_db()

    try:
        with conn.cursor() as cur:

            if role in ('admin', 'chairman'):
                cur.execute("""
                    SELECT * FROM department
                    ORDER BY ma_cty, ma_pb
                """)

            elif role == 'director':
                company_id = session.get('company_id')

                if not company_id:
                    return jsonify([])

                cur.execute("""
                    SELECT * FROM department
                    WHERE ma_cty = %s
                    ORDER BY ma_pb
                """, (company_id,))

            elif role == 'employee':
                department_id = session.get('department_id')

                if not department_id:
                    return jsonify([])

                cur.execute("""
                    SELECT * FROM department
                    WHERE ma_pb = %s
                """, (department_id,))

            else:
                return jsonify({
                    'success': False,
                    'message': 'Vai trò này không được xem danh sách phòng ban'
                }), 403

            rows = cur.fetchall()

            return jsonify(rows)

    except Exception:
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': 'Không thể tải danh sách phòng ban'
        }), 500

    finally:
        conn.close()


# =========================
# API XÓA PHÒNG BAN
# CHỈ ADMIN
# =========================
@app.route('/api/department/<ma_pb>', methods=['DELETE'])
def del_department(ma_pb):

    if 'user_id' not in session:
        return jsonify({
            'success': False,
            'message': 'Vui lòng đăng nhập'
        }), 401

    if session.get('role') != 'admin':
        return jsonify({
            'success': False,
            'message': 'Bạn không có quyền xóa phòng ban'
        }), 403

    conn = get_db()

    try:
        with conn.cursor() as cur:
            cur.execute(
                'DELETE FROM department WHERE ma_pb = %s',
                (ma_pb,)
            )

        conn.commit()

        return jsonify({'success': True})

    except Exception:
        conn.rollback()
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': 'Không thể xóa phòng ban'
        }), 500

    finally:
        conn.close()




# ==========================================
# API CONG TRINH - PHAN QUYEN RBAC
#   GET : loc theo vai tro (xem project_scope)
#   POST: chi admin; luu ca cong ty va phong ban tham gia
# ==========================================

@app.route('/api/project', methods=['GET', 'POST'])
@roles_required()
def api_project():

    role = session.get("role")

    conn = get_db()
    cursor = conn.cursor()

    try:

        # ==================================
        # POST: CHI ADMIN DUOC THEM / SUA
        # ==================================
        if request.method == 'POST':

            if role != 'admin':
                return jsonify({
                    "success": False,
                    "message": "Ban khong co quyen them hoac sua cong trinh"
                }), 403

            data = request.get_json(silent=True) or {}
            ma_ct = (data.get('ma_ct') or '').strip()

            if not ma_ct or not data.get('ten_ct'):
                return jsonify({
                    "success": False,
                    "message": "Thieu ma hoac ten cong trinh"
                }), 400

            company_ids = data.get('ma_cty_list')

            if company_ids is None:
                legacy_company_id = data.get('ma_cty')
                company_ids = [legacy_company_id] if legacy_company_id else []

            company_ids = list(dict.fromkeys(
                cid for cid in company_ids if cid
            ))

            # None = giao dien cu khong gui phong ban -> giu nguyen lien ket cu
            department_ids = data.get('ma_pb_list')
            if department_ids is not None:
                department_ids = list(dict.fromkeys(
                    pid for pid in department_ids if pid
                ))

                # Phong ban phai thuoc mot trong cac cong ty tham gia
                if department_ids:
                    cursor.execute('''
                        SELECT ma_pb, ma_cty
                        FROM department
                        WHERE ma_pb = ANY(%s)
                    ''', (department_ids,))
                    found = {r['ma_pb']: r['ma_cty'] for r in cursor.fetchall()}

                    missing = [pid for pid in department_ids if pid not in found]
                    if missing:
                        return jsonify({
                            "success": False,
                            "message": "Phong ban khong ton tai: " + ", ".join(missing)
                        }), 400

                    wrong = [pid for pid in department_ids
                             if found[pid] not in company_ids]
                    if wrong:
                        return jsonify({
                            "success": False,
                            "message": "Phong ban khong thuoc cong ty tham gia: "
                                       + ", ".join(wrong)
                        }), 400

            legacy_company_id = (
                company_ids[0] if company_ids
                else data.get('ma_cty')
            )

            cursor.execute('''
                INSERT INTO project
                (ma_ct, ten_ct, dia_diem, chu_dau_tu, trang_thai, ma_cty)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (ma_ct) DO UPDATE SET
                    ten_ct = EXCLUDED.ten_ct,
                    dia_diem = EXCLUDED.dia_diem,
                    chu_dau_tu = EXCLUDED.chu_dau_tu,
                    trang_thai = EXCLUDED.trang_thai,
                    ma_cty = EXCLUDED.ma_cty;
            ''', (
                ma_ct,
                data.get('ten_ct'),
                data.get('dia_diem'),
                data.get('chu_dau_tu'),
                data.get('trang_thai'),
                legacy_company_id
            ))

            cursor.execute(
                'DELETE FROM company_project WHERE ma_ct = %s',
                (ma_ct,)
            )

            for company_id in company_ids:
                cursor.execute('''
                    INSERT INTO company_project (ma_cty, ma_ct)
                    VALUES (%s, %s)
                    ON CONFLICT (ma_cty, ma_ct) DO NOTHING
                ''', (company_id, ma_ct))

            if department_ids is not None:
                cursor.execute(
                    'DELETE FROM department_project WHERE ma_ct = %s',
                    (ma_ct,)
                )
                for department_id in department_ids:
                    cursor.execute('''
                        INSERT INTO department_project (ma_pb, ma_ct)
                        VALUES (%s, %s)
                        ON CONFLICT (ma_pb, ma_ct) DO NOTHING
                    ''', (department_id, ma_ct))
            else:
                # Bo lien ket cua phong ban thuoc cong ty khong con tham gia
                cursor.execute('''
                    DELETE FROM department_project dp
                    USING department d
                    WHERE dp.ma_pb = d.ma_pb
                      AND dp.ma_ct = %s
                      AND NOT (d.ma_cty = ANY(%s))
                ''', (ma_ct, company_ids))

            conn.commit()

            return jsonify({"success": True})

        # ==================================
        # GET: LAY CONG TRINH THEO VAI TRO
        # ==================================
        scope_sql, scope_params = project_scope("p.ma_ct")

        cursor.execute(f'''
            SELECT p.*,
                   COALESCE(
                       (SELECT ARRAY_AGG(cp.ma_cty ORDER BY cp.ma_cty)
                        FROM company_project cp
                        WHERE cp.ma_ct = p.ma_ct),
                       ARRAY[]::VARCHAR[]
                   ) AS ma_cty_list,
                   COALESCE(
                       (SELECT ARRAY_AGG(dp.ma_pb ORDER BY dp.ma_pb)
                        FROM department_project dp
                        WHERE dp.ma_ct = p.ma_ct),
                       ARRAY[]::VARCHAR[]
                   ) AS ma_pb_list
            FROM project p
            WHERE {scope_sql}
            ORDER BY p.ma_ct
        ''', scope_params)

        return jsonify(cursor.fetchall())

    except Exception:
        conn.rollback()
        traceback.print_exc()

        return jsonify({
            "success": False,
            "message": "Khong the xu ly danh sach cong trinh"
        }), 500

    finally:
        cursor.close()
        conn.close()


# ==========================================
# XOA CONG TRINH - CHI ADMIN
# ==========================================

@app.route('/api/project/<ma_ct>', methods=['DELETE'])
@admin_required
def del_project(ma_ct):

    conn = get_db()
    cursor = conn.cursor()

    try:
        cursor.execute(
            'DELETE FROM project WHERE ma_ct = %s',
            (ma_ct,)
        )

        conn.commit()

        return jsonify({"success": True})

    except Exception:
        conn.rollback()
        traceback.print_exc()

        return jsonify({
            "success": False,
            "message": "Khong the xoa cong trinh"
        }), 500

    finally:
        cursor.close()
        conn.close()



# ==========================================
# API HANG MUC
#   GET : chi hang muc thuoc cong trinh duoc xem
#   POST: chi admin
# ==========================================
@app.route('/api/item', methods=['GET', 'POST'])
@roles_required()
def api_item():
    role = session.get('role')

    if request.method == 'POST':
        if role != 'admin':
            return jsonify({
                'success': False,
                'message': 'Bạn không có quyền thêm hoặc sửa hạng mục'
            }), 403

        data = request.get_json(silent=True) or {}

        if not data.get('ma_hm') or not data.get('ten_hm'):
            return jsonify({
                'success': False,
                'message': 'Thiếu mã hoặc tên hạng mục'
            }), 400

        conn = get_db()
        try:
            with conn.cursor() as cur:
                ma_ct = data.get('ma_ct') or None
                if ma_ct:
                    cur.execute('SELECT 1 FROM project WHERE ma_ct = %s', (ma_ct,))
                    if not cur.fetchone():
                        return jsonify({
                            'success': False,
                            'message': f'Công trình {ma_ct} không tồn tại'
                        }), 400

                cur.execute('''
                    INSERT INTO item (ma_hm, ten_hm, ma_ct, kinh_phi, tien_do)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (ma_hm) DO UPDATE SET
                        ten_hm = EXCLUDED.ten_hm,
                        ma_ct = EXCLUDED.ma_ct,
                        kinh_phi = EXCLUDED.kinh_phi,
                        tien_do = EXCLUDED.tien_do;
                ''', (data.get('ma_hm'), data.get('ten_hm'), ma_ct,
                      to_number_or_none(data.get('kinh_phi')), data.get('tien_do')))
            conn.commit()
            return jsonify({'success': True})
        except Exception:
            conn.rollback()
            traceback.print_exc()
            return jsonify({
                'success': False,
                'message': 'Không thể lưu hạng mục'
            }), 500
        finally:
            conn.close()

    scope_sql, scope_params = project_scope("i.ma_ct")
    if role in ('admin', 'chairman'):
        # Admin, chu tich thay ca hang muc chua gan cong trinh
        scope_sql = "TRUE"

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(f'''
                SELECT i.*
                FROM item i
                WHERE {scope_sql}
                ORDER BY i.ma_ct, i.ma_hm;
            ''', scope_params)
            return jsonify(cur.fetchall())
    except Exception:
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': 'Không thể tải danh sách hạng mục'
        }), 500
    finally:
        conn.close()


@app.route('/api/item/<ma_hm>', methods=['DELETE'])
@admin_required
def del_item(ma_hm):
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute('DELETE FROM item WHERE ma_hm = %s;', (ma_hm,))
        conn.commit()
        return jsonify({'success': True})
    except Exception:
        conn.rollback()
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': 'Không thể xóa hạng mục'
        }), 500
    finally:
        conn.close()


# ==========================================
# API TRA CUU
#   admin, chairman: tra cuu moi cong ty
#   director: chi cong ty cua minh
#   employee: cong ty cua minh, chi cong trinh phong ban minh tham gia
# ==========================================
@app.route('/api/search', methods=['GET'])
@roles_required()
def api_search():
    ma_cty = request.args.get('ma_cty')
    if not ma_cty:
        return jsonify({'success': False, 'message': 'Thiếu tham số ma_cty'}), 400

    role = session.get('role')
    if role in ('director', 'employee') and ma_cty != session.get('company_id'):
        return jsonify({
            'success': False,
            'message': 'Bạn chỉ được tra cứu công ty của mình'
        }), 403

    scope_sql, scope_params = project_scope("p.ma_ct")

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(f'''
                SELECT p.ten_ct,
                       i.ten_hm,
                       i.kinh_phi,
                       i.tien_do
                FROM item i
                JOIN project p ON i.ma_ct = p.ma_ct
                JOIN company_project cp ON cp.ma_ct = p.ma_ct
                WHERE cp.ma_cty = %s
                  AND {scope_sql}
                ORDER BY p.ma_ct, i.ma_hm;
            ''', [ma_cty] + scope_params)
            rows = cur.fetchall()
    except Exception:
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': 'Không thể tra cứu'
        }), 500
    finally:
        conn.close()

    total_money = sum(float(r['kinh_phi']) for r in rows if r['kinh_phi'] is not None)

    return jsonify({
        'success': True,
        'data': rows,
        'total_money': total_money
    })


# ==========================================
# API TONG QUAN & BAO CAO - CHU TICH (VA ADMIN)
# ==========================================
def parse_progress(value):
    """'45%' -> 45.0 ; khong doc duoc -> None"""
    if value is None:
        return None
    text = str(value).replace('%', '').replace(',', '.').strip()
    try:
        number = float(text)
    except ValueError:
        return None
    return max(0.0, min(100.0, number))


@app.route('/api/overview', methods=['GET'])
@roles_required('admin', 'chairman')
def api_overview():
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute('''
                SELECT
                    (SELECT COUNT(*) FROM company) AS companies,
                    (SELECT COUNT(*) FROM department) AS departments,
                    (SELECT COUNT(*) FROM project) AS projects,
                    (SELECT COUNT(*) FROM item) AS items,
                    (SELECT COALESCE(SUM(kinh_phi), 0) FROM item) AS total_budget
            ''')
            totals = cur.fetchone()

            cur.execute('''
                SELECT COALESCE(NULLIF(TRIM(trang_thai), ''), 'Chưa cập nhật') AS trang_thai,
                       COUNT(*) AS so_luong
                FROM project
                GROUP BY 1
                ORDER BY so_luong DESC, 1
            ''')
            by_status = cur.fetchall()

            cur.execute('''
                SELECT p.ma_ct, p.ten_ct, p.trang_thai,
                       COALESCE(
                           (SELECT STRING_AGG(c.ten_cty, ', ' ORDER BY c.ma_cty)
                            FROM company_project cp
                            JOIN company c ON c.ma_cty = cp.ma_cty
                            WHERE cp.ma_ct = p.ma_ct), ''
                       ) AS cong_ty,
                       COUNT(i.ma_hm) AS so_hang_muc,
                       COALESCE(SUM(i.kinh_phi), 0) AS kinh_phi,
                       ARRAY_REMOVE(ARRAY_AGG(i.tien_do), NULL) AS tien_do_list
                FROM project p
                LEFT JOIN item i ON i.ma_ct = p.ma_ct
                GROUP BY p.ma_ct
                ORDER BY p.ma_ct
            ''')
            projects = cur.fetchall()

            cur.execute('''
                SELECT c.ma_cty, c.ten_cty,
                       (SELECT COUNT(*) FROM department d
                        WHERE d.ma_cty = c.ma_cty) AS so_phong_ban,
                       (SELECT COUNT(*) FROM company_project cp
                        WHERE cp.ma_cty = c.ma_cty) AS so_cong_trinh,
                       (SELECT COALESCE(SUM(i.kinh_phi), 0)
                        FROM company_project cp
                        JOIN item i ON i.ma_ct = cp.ma_ct
                        WHERE cp.ma_cty = c.ma_cty) AS kinh_phi
                FROM company c
                ORDER BY c.ma_cty
            ''')
            companies = cur.fetchall()
    except Exception:
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': 'Không thể tải tổng quan'
        }), 500
    finally:
        conn.close()

    project_rows = []
    for p in projects:
        values = [v for v in (parse_progress(t) for t in (p['tien_do_list'] or []))
                  if v is not None]
        project_rows.append({
            'ma_ct': p['ma_ct'],
            'ten_ct': p['ten_ct'],
            'trang_thai': p['trang_thai'],
            'cong_ty': p['cong_ty'],
            'so_hang_muc': int(p['so_hang_muc']),
            'kinh_phi': float(p['kinh_phi'] or 0),
            'tien_do_tb': round(sum(values) / len(values), 1) if values else None
        })

    return jsonify({
        'success': True,
        'totals': {
            'companies': int(totals['companies']),
            'departments': int(totals['departments']),
            'projects': int(totals['projects']),
            'items': int(totals['items']),
            'total_budget': float(totals['total_budget'] or 0)
        },
        'by_status': [
            {'trang_thai': s['trang_thai'], 'so_luong': int(s['so_luong'])}
            for s in by_status
        ],
        'projects': project_rows,
        'companies': [
            {
                'ma_cty': c['ma_cty'],
                'ten_cty': c['ten_cty'],
                'so_phong_ban': int(c['so_phong_ban']),
                'so_cong_trinh': int(c['so_cong_trinh']),
                'kinh_phi': float(c['kinh_phi'] or 0)
            }
            for c in companies
        ]
    })


# Render dung duong dan nay de kiem tra web con song (khong goi database).
@app.route('/healthz')
def healthz():
    return jsonify({'status': 'ok'})


if __name__ == '__main__':
    # Chi dung khi chay thu tren may (PyCharm).
    # Tren Render, web chay bang lenh: gunicorn app:app
    app.run(debug=True)
