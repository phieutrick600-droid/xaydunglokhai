"""
KHOI TAO DATABASE MOI TU DAU (Neon hoac Render Free)

Chay mot lan (PyCharm: chuot phai file -> Run 'setup_new_db'):
  1. Dan connection string cua server moi (vi du Neon: .../neondb?sslmode=require).
  2. Nhap ten database: lokhai_rbac_dev (ban thu tren may) hoac lokhai_prod
     (ban chay that tren Render). Script tao database (neu chua co) va du cac bang.
  3. Nhap email Admin (email da co trong Firebase) -> tao san tai khoan Admin
     dang hoat dong. Lan dang nhap dau tien he thong tu lien ket Firebase UID.

Du lieu mau (cong ty, phong ban, cong trinh, hang muc) se tu duoc tao
khi Admin dang nhap lan dau vao trang chu.
"""

import tkinter as tk
from tkinter import simpledialog
from urllib.parse import urlparse, urlunparse

import psycopg2
from psycopg2 import sql

DATABASE_NAME = "lokhai_rbac_dev"

SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS company (
        ma_cty VARCHAR(50) PRIMARY KEY,
        ten_cty VARCHAR(255) NOT NULL,
        dia_chi TEXT,
        so_dien_thoai VARCHAR(20),
        nguoi_dai_dien VARCHAR(100)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS department (
        ma_pb VARCHAR(50) PRIMARY KEY,
        ten_pb VARCHAR(255) NOT NULL,
        ma_cty VARCHAR(50) REFERENCES company(ma_cty) ON DELETE CASCADE,
        truong_phong VARCHAR(100),
        so_nhan_su INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS project (
        ma_ct VARCHAR(50) PRIMARY KEY,
        ten_ct VARCHAR(255) NOT NULL,
        dia_diem TEXT,
        chu_dau_tu VARCHAR(255),
        trang_thai VARCHAR(100),
        ma_cty VARCHAR(50)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS company_project (
        ma_cty VARCHAR(50) NOT NULL REFERENCES company(ma_cty) ON DELETE CASCADE,
        ma_ct VARCHAR(50) NOT NULL REFERENCES project(ma_ct) ON DELETE CASCADE,
        vai_tro VARCHAR(100),
        PRIMARY KEY (ma_cty, ma_ct)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS department_project (
        ma_pb VARCHAR(50) NOT NULL REFERENCES department(ma_pb) ON DELETE CASCADE,
        ma_ct VARCHAR(50) NOT NULL REFERENCES project(ma_ct) ON DELETE CASCADE,
        PRIMARY KEY (ma_pb, ma_ct)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS item (
        ma_hm VARCHAR(50) PRIMARY KEY,
        ten_hm VARCHAR(255) NOT NULL,
        ma_ct VARCHAR(50) REFERENCES project(ma_ct) ON DELETE CASCADE,
        kinh_phi NUMERIC(15, 2),
        tien_do VARCHAR(100)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS users (
        id BIGSERIAL PRIMARY KEY,
        firebase_uid VARCHAR(128) UNIQUE,
        email VARCHAR(255) UNIQUE NOT NULL,
        full_name VARCHAR(255) NOT NULL,
        role VARCHAR(20) NOT NULL DEFAULT 'employee'
            CHECK (role IN ('admin', 'chairman', 'director', 'employee')),
        company_id VARCHAR(50) REFERENCES company(ma_cty) ON DELETE SET NULL,
        department_id VARCHAR(50) REFERENCES department(ma_pb) ON DELETE SET NULL,
        status VARCHAR(20) NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'active', 'suspended')),
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
]


def ask(title, prompt, secret=False):
    root = tk.Tk()
    root.withdraw()
    value = simpledialog.askstring(title, prompt, show="*" if secret else None)
    root.destroy()
    return (value or "").strip()


def with_database(url, dbname):
    parts = urlparse(url)
    return urlunparse(parts._replace(path="/" + dbname))


def with_ssl(url):
    parts = urlparse(url)
    if "sslmode=" in (parts.query or ""):
        return url
    query = (parts.query + "&" if parts.query else "") + "sslmode=require"
    return urlunparse(parts._replace(query=query))


def main():
    print("=== KHOI TAO DATABASE MOI ===")

    server_url = ask("Database moi",
                     "Dán connection string của database MỚI (Neon / Render Free):",
                     secret=True)
    if not server_url:
        print("Chua nhap connection string.")
        return
    server_url = with_ssl(server_url)

    if "render.com" in (urlparse(server_url).hostname or "") and "dboh58hsrm7s73bvc14g" in server_url:
        print("Dung lai! Day la database cu da het han tren Render.")
        return

    database_name = ask("Ten database",
                        "Tên database cần tạo (lokhai_rbac_dev = bản thử trên máy, lokhai_prod = bản chạy thật trên Render):") or DATABASE_NAME
    if not database_name.replace("_", "").isalnum():
        print("Ten database chi gom chu, so va dau gach duoi.")
        return

    # 1. Tao database
    try:
        conn = psycopg2.connect(server_url, connect_timeout=30)
    except Exception as error:
        print("Khong ket noi duoc. Kiem tra lai connection string.")
        print("Chi tiet:", error)
        return

    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (database_name,))
            if cur.fetchone():
                print(f"Database {database_name} da ton tai.")
            else:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name)))
                print(f"Da tao database {database_name}.")
    except Exception as error:
        print(f"Khong tao duoc database {database_name}.")
        print(f"Hay tao tay database ten '{database_name}' trong trang quan ly (Neon: Databases -> New Database) roi chay lai.")
        print("Chi tiet:", error)
        return
    finally:
        conn.close()

    db_url = with_database(server_url, database_name)

    # 2. Tao bang
    conn = psycopg2.connect(db_url, connect_timeout=30)
    try:
        with conn.cursor() as cur:
            for statement in SCHEMA:
                cur.execute(statement)
        conn.commit()
        print("Da tao du cac bang: company, department, project, company_project,")
        print("                    department_project, item, users.")

        # 3. Tai khoan Admin dau tien
        email = ask("Tai khoan Admin",
                    "Email Admin (đã có trong Firebase), ví dụ phieutrick600@gmail.com:")
        if email:
            full_name = ask("Tai khoan Admin", "Họ tên Admin:") or email
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO users (email, full_name, role, status)
                    VALUES (%s, %s, 'admin', 'active')
                    ON CONFLICT (email) DO UPDATE
                        SET role = 'admin', status = 'active',
                            company_id = NULL, department_id = NULL
                    RETURNING id
                """, (email.lower(), full_name))
                admin_id = cur.fetchone()[0]
            conn.commit()
            print(f"Da tao tai khoan Admin: {email.lower()} (id {admin_id}).")
        else:
            print("Bo qua tao Admin. Co the dang ky tren web roi chay promote_first_admin.py.")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    print()
    print("HOAN TAT!")
    print(f"DATABASE_URL moi = connection string cua ban, doi ten database cuoi duong dan thanh /{database_name}")
    print("  (vi du: ...neon.tech/neondb?sslmode=require  ->  ...neon.tech/" + database_name + "?sslmode=require)")


if __name__ == "__main__":
    main()
