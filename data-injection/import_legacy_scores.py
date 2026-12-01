import glob
import os
import re
import sys
import zipfile
import xml.etree.ElementTree as ET

from sqlalchemy.exc import IntegrityError

from app.database import SessionLocal
from app.models import Contest, Subscription, User

DATA_DIR = "/app/data-injection"
BATCH_SIZE = 500
PERSIAN_ARABIC_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

# بعد از ساختن مسابقات در پنل ادمین، آیدی دیتابیس هر مرحله را اینجا بگذارید
# (یا به صورت تکی با دستور: python import_legacy_scores.py <stage> <contest_id> اجرا کنید)
CONTEST_ID_MAP = {
    # "1": 22,
    # "2": 23,
    # "3": 24,
    # "4": 25,
    # "5": 26,
    # "6": 27,
    # "7": 28,
    # "8": 29,
    # "9": 30,
    # "10": 31,
    # "11": 32,
    # "13": 33,
    # "14": 34,
    # "15": 35,
    # "16": 36,
}

# اگر سقف نمره خام یک مرحله را می‌خواهید دستی مشخص کنید اینجا بگذارید؛
# در غیر این صورت اسکریپت خودکار بیشینه نمره خام همان مرحله را از فایل‌ها محاسبه می‌کند.
MAX_SCORE_OVERRIDE = {
    # "2": 130.0,
    # "13": 130.0,
}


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
    if not s or len(s) < 5 or len(set(s)) == 1:
        return None
    return s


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


def _natural_sort_key(path: str):
    parts = re.split(r"(\d+)", os.path.basename(path))
    return [int(p) if p.isdigit() else p.lower() for p in parts]


def get_stage_files(data_dir: str = DATA_DIR):
    """گروه‌بندی خودکار فایل‌ها بر اساس شماره مرحله (مثلاً 3-1.xlsx و 3-2.xlsx -> '3')."""
    groups = {}
    all_files = sorted(
        glob.glob(os.path.join(data_dir, "*.csv"))
        + glob.glob(os.path.join(data_dir, "*.xlsx")),
        key=_natural_sort_key,
    )
    for path in all_files:
        name = os.path.basename(path)
        m = re.match(r"^(\d+)", name)
        if not m:
            continue
        stage = m.group(1)
        groups.setdefault(stage, []).append(path)
    return groups


def extract_stage_rows(files):
    """استخراج (phone, nid, raw_score, csv_ans_count) برای همه فایل‌های یک مرحله."""
    records = []
    for path in files:
        ext = os.path.splitext(path)[1].lower()
        if ext == ".csv":
            with open(path, mode="r", encoding="utf-16") as f:
                next(f, None)
                next(f, None)
                next(f, None)
                for line in f:
                    row = line.strip("\r\n").split("\t")
                    if len(row) < 33:
                        continue
                    phone = normalize_phone(row[3])
                    nid = normalize_nid(row[2])
                    try:
                        raw_score = float(to_ascii_digits(row[32]))
                    except ValueError:
                        raw_score = 0.0
                    ans_count = sum(
                        1 for i in range(7, 30) if i < len(row) and row[i].strip()
                    )
                    records.append((phone, nid, raw_score, ans_count))
        elif ext == ".xlsx":
            rows = iter_xlsx_rows(path)
            header = next(rows, None)
            if not header:
                continue
            h_clean = [h.strip() for h in header]

            def find_col(pred):
                return next((i for i, h in enumerate(h_clean) if pred(h)), None)

            idx_nid = find_col(lambda h: "کد ملی" in h or "کدملی" in h or "پاسپورٹ" in h)
            idx_phone = find_col(lambda h: "تلفن" in h or "موبایل" in h or "موبائل" in h)
            idx_score = find_col(
                lambda h: h in ("نتیجه آزمون", "فرمول", "امتیاز پاسخ", "نمره")
            )
            if idx_score is None and h_clean:
                idx_score = len(h_clean) - 1

            for row in rows:
                phone = (
                    normalize_phone(row[idx_phone])
                    if idx_phone is not None and idx_phone < len(row)
                    else ""
                )
                nid = (
                    normalize_nid(row[idx_nid])
                    if idx_nid is not None and idx_nid < len(row)
                    else None
                )
                raw_val = (
                    to_ascii_digits(row[idx_score])
                    if idx_score is not None and idx_score < len(row)
                    else ""
                )
                try:
                    raw_score = float(raw_val) if raw_val else 0.0
                except ValueError:
                    raw_score = 0.0
                records.append((phone, nid, raw_score, None))
    return records


def _flush_subs(db, batch):
    if not batch:
        return 0
    try:
        db.bulk_save_objects(batch)
        db.commit()
        return len(batch)
    except IntegrityError:
        db.rollback()
        inserted = 0
        for s in batch:
            try:
                with db.begin_nested():
                    db.add(s)
                    db.flush()
                inserted += 1
            except IntegrityError:
                continue
        db.commit()
        return inserted


def inspect_all_stages(data_dir: str = DATA_DIR):
    groups = get_stage_files(data_dir)
    for stage in sorted(groups.keys(), key=int):
        files = groups[stage]
        records = extract_stage_rows(files)
        raw_scores = [r[2] for r in records]
        max_s = max(raw_scores) if raw_scores else 0
        min_s = min(raw_scores) if raw_scores else 0
        print(
            f"Stage {stage:>2} | files={len(files):>2} | rows={len(records):>6} "
            f"| score min={min_s:.0f}, max={max_s:.0f}"
        )


def import_stage_scores(stage: str, target_contest_id: int, data_dir: str = DATA_DIR):
    groups = get_stage_files(data_dir)
    files = groups.get(str(stage))
    if not files:
        print(f"Error: No files found for stage '{stage}' in {data_dir}")
        return

    db = SessionLocal()
    try:
        contest = (
            db.query(Contest)
            .filter(Contest.id == target_contest_id, Contest.deleted_at.is_(None))
            .first()
        )
        if not contest:
            print(f"Error: Contest ID {target_contest_id} not found in DB!")
            return

        print(f"\n=== Importing Stage {stage} -> Contest ID {target_contest_id} ({contest.title}) ===")
        records = extract_stage_rows(files)
        if not records:
            print("No records found.")
            return

        # تعیین سقف نمره برای تبدیل به درصد (برای xlsx)
        is_csv_stage = any(r[3] is not None for r in records)
        if not is_csv_stage:
            max_score = MAX_SCORE_OVERRIDE.get(
                str(stage), max((r[2] for r in records), default=100.0)
            )
            if max_score <= 0:
                max_score = 100.0
            print(f"Detected max raw score for stage {stage}: {max_score}")
        else:
            max_score = None

        users = db.query(User.id, User.phone_number, User.national_id).all()
        phone_to_uid = {
            normalize_phone(u.phone_number): u.id for u in users if u.phone_number
        }
        nid_to_uid = {
            normalize_nid(u.national_id): u.id
            for u in users
            if u.national_id and normalize_nid(u.national_id)
        }

        existing_sub_uids = {
            row.user_id
            for row in db.query(Subscription.user_id)
            .filter(Subscription.contest_id == target_contest_id)
            .all()
        }

        batch = []
        inserted = 0
        skipped_dup = 0
        skipped_no_user = 0

        for phone, nid, raw_score, ans_count in records:
            uid = None
            if phone and phone in phone_to_uid:
                uid = phone_to_uid[phone]
            elif nid and nid in nid_to_uid:
                uid = nid_to_uid[nid]

            if not uid:
                skipped_no_user += 1
                continue

            if uid in existing_sub_uids:
                skipped_dup += 1
                continue

            if ans_count is not None:
                percentage = (
                    0 if ans_count == 0 else int(round((raw_score / ans_count) * 100))
                )
            else:
                percentage = int(round((raw_score / max_score) * 100))

            percentage = max(0, min(100, percentage))

            batch.append(
                Subscription(
                    user_id=uid,
                    contest_id=target_contest_id,
                    score=percentage,
                    is_left=0,
                )
            )
            existing_sub_uids.add(uid)

            if len(batch) >= BATCH_SIZE:
                inserted += _flush_subs(db, batch)
                batch = []

        if batch:
            inserted += _flush_subs(db, batch)

        print(
            f"[OK] Stage {stage} -> Contest {target_contest_id}: "
            f"+{inserted} inserted | {skipped_dup} duplicate skipped | "
            f"{skipped_no_user} user not found"
        )
    except Exception as e:
        db.rollback()
        print(f"Error during score migration for stage {stage}: {e}")
        raise
    finally:
        db.close()


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "--inspect":
        inspect_all_stages()
    elif len(sys.argv) == 3:
        import_stage_scores(sys.argv[1], int(sys.argv[2]))
    else:
        if not CONTEST_ID_MAP:
            print(
                "Usage:\n"
                "  python import_legacy_scores.py --inspect\n"
                "  python import_legacy_scores.py <stage_number> <contest_id>\n"
                "Or fill CONTEST_ID_MAP inside the file and run with no arguments."
            )
            sys.exit(1)
        for stg, cid in CONTEST_ID_MAP.items():
            if cid is not None:
                import_stage_scores(stg, cid)