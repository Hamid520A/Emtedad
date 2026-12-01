import glob
import os
import re
import secrets
import zipfile
import xml.etree.ElementTree as ET

from sqlalchemy.exc import IntegrityError

from app.auth import get_password_hash
from app.database import SessionLocal
from app.models import User

DATA_DIR = "/app/data-injection"
BATCH_SIZE = 500
PERSIAN_ARABIC_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def to_ascii_digits(value: str) -> str:
    return (value or "").translate(PERSIAN_ARABIC_DIGITS).strip()


def normalize_phone(raw: str) -> str:
    s = re.sub(r"[\s\-()]+", "", to_ascii_digits(raw))
    if s.startswith("+98"):
        s = "0" + s[3:]
    elif s.startswith("0098"):
        s = "0" + s[4:]
    elif s.startswith("98") and len(s) == 12:
        s = "0" + s[2:]
    elif s.startswith("9") and len(s) == 10:
        s = "0" + s
    return s


def normalize_nid(raw: str):
    s = re.sub(r"[\s\-]+", "", to_ascii_digits(raw))
    # نادیده گرفتن مقادیر خالی یا ساختگی مثل 000 یا 0000000000
    if not s or len(s) < 5 or len(set(s)) == 1:
        return None
    return s


def map_gender(raw: str):
    g = to_ascii_digits(raw)
    if g in ("برادر", "آقا", "مرد", "1"):
        return "male"
    if g in ("خواهر", "خانم", "خاتون", "0"):
        return "female"
    return None


def _col_ref_to_idx(cell_ref: str) -> int:
    col = 0
    for ch in cell_ref:
        if "A" <= ch <= "Z":
            col = col * 26 + (ord(ch) - ord("A") + 1)
        elif "a" <= ch <= "z":
            col = col * 26 + (ord(ch) - ord("a") + 1)
        else:
            break
    return col - 1


def iter_xlsx_rows(path: str):
    """خواندن فایل xlsx بدون نیاز به openpyxl (صرفاً با کتابخانه استاندارد پایتون)."""
    with zipfile.ZipFile(path, "r") as z:
        shared_strings = []
        if "xl/sharedStrings.xml" in z.namelist():
            with z.open("xl/sharedStrings.xml") as f:
                for _, elem in ET.iterparse(f, events=("end",)):
                    if elem.tag.endswith("}si") or elem.tag == "si":
                        texts = [
                            t.text or ""
                            for t in elem.iter()
                            if t.tag.endswith("}t") or t.tag == "t"
                        ]
                        shared_strings.append("".join(texts))
                        elem.clear()

        sheet_names = sorted(
            n for n in z.namelist()
            if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
        )
        if not sheet_names:
            return

        with z.open(sheet_names[0]) as f:
            for _, elem in ET.iterparse(f, events=("end",)):
                if elem.tag.endswith("}row") or elem.tag == "row":
                    row_dict = {}
                    max_col = -1
                    auto_col = 0
                    for c in elem:
                        if not (c.tag.endswith("}c") or c.tag == "c"):
                            continue
                        ref = c.attrib.get("r")
                        col_idx = _col_ref_to_idx(ref) if ref else auto_col
                        auto_col = col_idx + 1
                        if col_idx > max_col:
                            max_col = col_idx

                        cell_type = c.attrib.get("t", "")
                        val = ""
                        if cell_type == "s":
                            v_el = next(
                                (ch for ch in c if ch.tag.endswith("}v") or ch.tag == "v"),
                                None,
                            )
                            if v_el is not None and v_el.text is not None:
                                idx = int(v_el.text)
                                val = shared_strings[idx] if idx < len(shared_strings) else ""
                        elif cell_type == "inlineStr":
                            texts = [
                                t.text or ""
                                for t in c.iter()
                                if t.tag.endswith("}t") or t.tag == "t"
                            ]
                            val = "".join(texts)
                        else:
                            v_el = next(
                                (ch for ch in c if ch.tag.endswith("}v") or ch.tag == "v"),
                                None,
                            )
                            if v_el is not None and v_el.text is not None:
                                val = v_el.text
                        row_dict[col_idx] = val
                    yield [row_dict.get(i, "") for i in range(max_col + 1)]
                    elem.clear()


def iter_records_from_file(path: str):
    """استخراج یکپارچه (first_name, last_name, nid, phone, gender) از csv یا xlsx."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".csv":
        with open(path, mode="r", encoding="utf-16") as f:
            next(f, None)
            next(f, None)
            next(f, None)
            for line in f:
                row = line.strip("\r\n").split("\t")
                if len(row) < 7:
                    continue
                yield (
                    row[0].strip(),
                    row[1].strip(),
                    normalize_nid(row[2]),
                    normalize_phone(row[3]),
                    map_gender(row[6]),
                )
    elif ext == ".xlsx":
        rows = iter_xlsx_rows(path)
        header = next(rows, None)
        if not header:
            return
        h_clean = [h.strip() for h in header]

        def find_col(pred):
            return next((i for i, h in enumerate(h_clean) if pred(h)), None)

        idx_first = find_col(lambda h: h == "نام")
        idx_last = find_col(lambda h: "نام خانوادگی" in h or "خاندانی نام" in h)
        idx_nid = find_col(lambda h: "کد ملی" in h or "کدملی" in h or "پاسپورٹ" in h)
        idx_phone = find_col(lambda h: "تلفن" in h or "موبایل" in h or "موبائل" in h)
        idx_gender = find_col(lambda h: "جنسیت" in h or "آقا/خانم" in h)

        if idx_phone is None:
            print(f"[WARN] Phone column not found in {os.path.basename(path)} — skipped.")
            return

        for row in rows:
            first_name = row[idx_first].strip() if idx_first is not None and idx_first < len(row) else ""
            last_name = row[idx_last].strip() if idx_last is not None and idx_last < len(row) else ""
            nid = normalize_nid(row[idx_nid]) if idx_nid is not None and idx_nid < len(row) else None
            phone = normalize_phone(row[idx_phone]) if idx_phone < len(row) else ""
            gender = map_gender(row[idx_gender]) if idx_gender is not None and idx_gender < len(row) else None
            yield (first_name, last_name, nid, phone, gender)


def _natural_sort_key(path: str):
    parts = re.split(r"(\d+)", os.path.basename(path))
    return [int(p) if p.isdigit() else p.lower() for p in parts]


def _flush_batch(db, batch):
    """ذخیره دسته‌ای؛ اگر تداخل هم‌زمان رخ داد تک‌به‌تک و ایمن ذخیره می‌کند."""
    if not batch:
        return 0
    try:
        db.bulk_save_objects(batch)
        db.commit()
        return len(batch)
    except IntegrityError:
        db.rollback()
        inserted = 0
        for u in batch:
            try:
                with db.begin_nested():
                    db.add(u)
                    db.flush()
                inserted += 1
            except IntegrityError:
                continue
        db.commit()
        return inserted


def import_all_legacy_users(data_dir: str = DATA_DIR):
    files = sorted(
        glob.glob(os.path.join(data_dir, "*.csv"))
        + glob.glob(os.path.join(data_dir, "*.xlsx")),
        key=_natural_sort_key,
    )
    if not files:
        print(f"No CSV/XLSX files found in {data_dir}")
        return

    db = SessionLocal()
    total_inserted = 0
    total_skipped = 0
    new_users = []

    try:
        print("Loading existing users from database...")
        existing_phones = {
            normalize_phone(p[0])
            for p in db.query(User.phone_number).all()
            if p[0]
        }
        existing_national_ids = {
            normalize_nid(n[0])
            for n in db.query(User.national_id).all()
            if n[0] and normalize_nid(n[0])
        }
        existing_wallet_codes = {
            c[0] for c in db.query(User.wallet_code).all() if c[0]
        }

        default_password_hash = get_password_hash("123456")

        for path in files:
            file_inserted = 0
            file_skipped = 0
            for first_name, last_name, nid, phone, gender in iter_records_from_file(path):
                if not phone:
                    file_skipped += 1
                    continue

                if phone in existing_phones:
                    file_skipped += 1
                    continue

                if nid and nid in existing_national_ids:
                    file_skipped += 1
                    continue

                # تولید wallet_code کاملاً یکتا با چک زنده در دیتابیس
                while True:
                    new_wallet_code = str(secrets.randbelow(900_000) + 100_000)
                    if new_wallet_code in existing_wallet_codes:
                        continue
                    exists_in_db = (
                        db.query(User.id)
                        .filter(User.wallet_code == new_wallet_code)
                        .first()
                    )
                    if not exists_in_db:
                        existing_wallet_codes.add(new_wallet_code)
                        break

                new_users.append(
                    User(
                        first_name=first_name or None,
                        last_name=last_name or None,
                        national_id=nid,
                        phone_number=phone,
                        gender=gender,
                        password=default_password_hash,
                        wallet_code=new_wallet_code,
                        is_active=1,
                    )
                )
                existing_phones.add(phone)
                if nid:
                    existing_national_ids.add(nid)

                if len(new_users) >= BATCH_SIZE:
                    added = _flush_batch(db, new_users)
                    file_inserted += added
                    total_inserted += added
                    new_users = []

            if new_users:
                added = _flush_batch(db, new_users)
                file_inserted += added
                total_inserted += added
                new_users = []

            total_skipped += file_skipped
            print(
                f"[OK] {os.path.basename(path)}: +{file_inserted} new users, "
                f"{file_skipped} skipped (duplicate/empty)"
            )

        print(
            f"\nDone! Total new users inserted: {total_inserted} "
            f"| Total skipped: {total_skipped}"
        )

    except Exception as e:
        db.rollback()
        print(f"Error during user migration: {e}")
        raise
    finally:
        db.close()


if __name__ == "__main__":
    import_all_legacy_users()