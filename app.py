"""Dashboard gratis: baca halaman publik Trading Economics jika tersedia."""
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from html import escape, unescape
import re
from textwrap import fill
from zoneinfo import ZoneInfo

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
import json
import math
import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader
import streamlit as st
import report
if getattr(report, "REPORT_VERSION", 0) != 37:
    st.error("File app.py dan report.py tidak berasal dari versi yang sama. Gunakan keduanya dari ZIP versi terbaru.")
    st.stop()
from report import preview, png, MONTHS

st.set_page_config(page_title="Update Komoditas", layout="wide")

URL = "https://tradingeconomics.com"
NAMES = {
    "Nikel": "/commodity/nickel",
    "Brent Oil": "/commodity/brent-crude-oil",
    "Coal": "/commodity/coal",
    "Natural Gas": "/commodity/natural-gas",
}
LABELS = {"Nikel": "nickel", "Brent Oil": "brent oil", "Coal": "coal", "Natural Gas": "natural gas"}
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; personal commodity report)"}
COLS = ["Komoditas", "Latest Price", "Unit", "Day %", "Month %", "Year %",
        "Low 1Y", "High 1Y", "Tanggal Low", "Tanggal High", "Reason", "Link berita", "Waktu sumber", "Acuan rentang", "Tanggal cek Low-High", "Status"]
TODAY = datetime.now(ZoneInfo("Asia/Jakarta")).date()


def quote_date(raw):
    """Tanggal kutipan; format TE pada tabel biasanya Sep/25."""
    text = str(raw or "").strip()
    if not text or "%" in text:
        return None
    for pattern in ("%Y-%m-%d", "%b/%d/%Y", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            pass
    try:
        month_day = datetime.strptime(text, "%b/%d").date()
        parsed = month_day.replace(year=TODAY.year)
        return parsed if parsed <= TODAY + timedelta(days=1) else parsed.replace(year=TODAY.year-1)
    except ValueError:
        return None


def trading_days_old(when):
    if when is None or when > TODAY:
        return None
    return sum((when + timedelta(days=i)).weekday() < 5 for i in range(1, (TODAY-when).days+1))


def is_fresh(raw):
    age = trading_days_old(quote_date(raw))
    return age is not None and age <= 1


def fetch_html(url):
    response = requests.get(url, headers={**HEADERS, "Cache-Control": "no-cache", "Pragma": "no-cache"}, timeout=15)
    response.raise_for_status()
    if "captcha" in response.url.lower():
        raise ValueError("Halaman meminta verifikasi browser")
    return BeautifulSoup(response.text, "html.parser")


def clean_num(text):
    match = re.search(r"[-+]?\d[\d,.]*", str(text))
    return match.group(0).replace(",", "") if match else ""


def concise_source(paragraph):
    """Ringkasan ekstraktif: kalimat sumber, tanpa menciptakan alasan baru."""
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z])", paragraph.strip())
    sentences = [x for x in sentences if x.strip()]
    causal = re.compile(r"\b(as|amid|because|due to|driven|weigh|supply|demand|inventor|stock|shipment|production|weather|export|import|geopolit|outage|sanction|consumption|forecast|war|conflict)\w*\b", re.I)
    selected = [x for x in sentences if causal.search(x)][:2]
    if not selected:
        selected = sentences[:2]
    return " ".join(selected)


def detail_fields(text, label):
    """Ambil Yearly dan ringkasan beratribusi dari halaman detail publik."""
    yearly = re.search(r"\bYearly\s+([+-]?\d+(?:\.\d+)?)%", text, re.I)
    summary = re.search(rf"{re.escape(LABELS[label])}\s*-\s*Summary\s+(.+?)\s+{re.escape(LABELS[label])}\s*-\s*Stats", text, re.I | re.S)
    paragraph = re.sub(r"\s+", " ", summary.group(1)).strip() if summary else ""
    return (yearly.group(1) if yearly else "", concise_source(paragraph))


def detail_market_fields(soup):
    """Angka pada header halaman detail, dengan presisi sesuai yang diterbitkan."""
    grid = soup.select_one("#market_stats_grid")
    if not grid:
        return {}
    result = {}
    last = grid.select_one("#market_last")
    day = grid.select_one("#market_daily_Pchg")
    if last:
        result["Latest Price"] = clean_num(last.get_text(" ", strip=True))
    if day:
        result["Day %"] = clean_num(day.get_text(" ", strip=True))
    for block in grid.select(".market-header-value"):
        header = block.select_one(".te-market-header")
        if not header:
            continue
        name = header.get_text(" ", strip=True).lower()
        key = {"monthly": "Month %", "yearly": "Year %"}.get(name)
        if key:
            match = re.search(r"[+-]?\d+(?:\.\d+)?%", block.get_text(" ", strip=True))
            if match:
                result[key] = clean_num(match.group(0))
    return result


def detail_update_date(text, label):
    """Tanggal *kutipan harga* pada Stats, bukan tanggal halaman terakhir diedit."""
    match = re.search(
        rf"{re.escape(LABELS[label])}\s*-\s*Stats\b(.+?){re.escape(LABELS[label])}\s*-\s*Forecast\b",
        text, re.I | re.S,
    )
    if not match:
        return None
    stats = match.group(1).split("Historically", 1)[0]
    dates = re.findall(r"\b(?:rose|fell|climbed|dropped|declined|increased|decreased|traded|stood)\b.{0,120}?\bon\s+([A-Za-z]+\s+\d{1,2}(?:st|nd|rd|th)?,?\s+(?:of\s+)?\d{4})", stats, re.I)
    if not dates:
        return None
    normalized = re.sub(r"(\d{1,2})(?:st|nd|rd|th)\b", r"\1", dates[0], flags=re.I).replace(",", "")
    normalized = re.sub(r"\s+of\s+", " ", normalized, flags=re.I)
    try:
        return datetime.strptime(normalized, "%B %d %Y").date()
    except ValueError:
        return None


RANGE_FIELDS = ("Komoditas", "Low 1Y", "High 1Y", "Tanggal Low", "Tanggal High", "Tanggal cek Low-High")


def setting_text(value):
    if value is None or pd.isna(value):
        return ""
    text = str(value).strip()
    return "" if text.lower() in ("nan", "none", "nat") else text


def export_ranges(frame):
    return json.dumps([{key: setting_text(row.get(key, "")) for key in RANGE_FIELDS}
                       for _, row in frame.iterrows()], ensure_ascii=False, indent=2)


def restore_ranges(frame, records):
    if not isinstance(records, list):
        raise ValueError("Gunakan file low_high_te.json yang diunduh dari aplikasi")
    restored = frame.copy()
    seen = set()
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("Setiap baris pengaturan harus berupa objek")
        label = setting_text(record.get("Komoditas"))
        if label not in NAMES or label in seen:
            raise ValueError(f"Komoditas tidak dikenal atau berulang: {label}")
        seen.add(label)
        values = {key: setting_text(record.get(key)) for key in RANGE_FIELDS[1:]}
        for key in ("Low 1Y", "High 1Y"):
            if values[key]:
                try:
                    number = float(values[key].replace(",", ""))
                except ValueError:
                    raise ValueError(f"{label}: {key} harus berupa angka") from None
                if not math.isfinite(number) or number <= 0:
                    raise ValueError(f"{label}: {key} harus berupa angka positif")
                values[key] = str(number)
        if values["Low 1Y"] and values["High 1Y"] and float(values["Low 1Y"]) >= float(values["High 1Y"]):
            raise ValueError(f"{label}: Low harus lebih kecil dari High")
        for date_field in ("Tanggal Low", "Tanggal High", "Tanggal cek Low-High"):
            date_text = values[date_field]
            if date_text:
                try:
                    checked = datetime.strptime(date_text, "%Y-%m-%d").date()
                except ValueError:
                    raise ValueError(f"{label}: {date_field} gunakan YYYY-MM-DD") from None
                if checked > TODAY:
                    raise ValueError(f"{label}: {date_field} tidak boleh di masa depan")
                values[date_field] = checked.isoformat()
        mask = restored["Komoditas"] == label
        for key, value in values.items():
            restored.loc[mask, key] = value
    return restored


def compact_dollars(value):
    return re.sub(r"\$\s+(?=\d)", "$", str(value or ""))


def translation_chunks(text, limit=450):
    """Batas layanan dihitung dalam byte UTF-8, bukan panjang paragraf."""
    chunks, current = [], ""
    for word in str(text).split():
        candidate = (current + " " + word).strip()
        if len(candidate.encode("utf-8")) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        # Pecah token panjang juga agar setiap permintaan memenuhi batas.
        for char in word:
            if len((current + char).encode("utf-8")) > limit:
                chunks.append(current)
                current = ""
            current += char
    if current:
        chunks.append(current)
    return chunks


@st.cache_data(ttl=86400, show_spinner=False)
def translate_chunk_v36(english):
    response = requests.get(
        "https://api.mymemory.translated.net/get",
        params={"q": english, "langpair": "en|id"}, timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    response_data = payload.get("responseData")
    raw_translation = response_data.get("translatedText") if isinstance(response_data, dict) else None
    if not isinstance(raw_translation, str):
        raise ValueError("Layanan terjemahan tidak memberikan hasil")
    translated = unescape(raw_translation).strip()
    if payload.get("quotaFinished") or str(payload.get("responseStatus")) != "200" or translated.casefold() in ("", "none", "null", "nan", "undefined") or translated.casefold() == english.casefold():
        raise ValueError("Layanan terjemahan tidak memberikan hasil bahasa Indonesia")
    return compact_dollars(translated)


def translate_summary(english):
    # Kesalahan tidak disimpan dalam cache; klik ambil data akan mencoba lagi.
    return " ".join(translate_chunk_v36(chunk) for chunk in translation_chunks(english))


def collect_public():
    """Permintaan rendah: satu halaman daftar dan satu halaman per komoditas."""
    soup = fetch_html(URL + "/commodities")
    data = {}
    for label, path in NAMES.items():
        row = {
            "Komoditas": label, "Latest Price": "", "Unit": "",
            "Day %": "", "Month %": "", "Year %": "", "Low 1Y": "",
            "High 1Y": "", "Reason": "", "Link berita": "",
            "Waktu sumber": "", "Acuan rentang": "", "Status": "Belum ditemukan",
        }
        anchor = soup.find("a", href=lambda h: bool(h and h.lower().rstrip("/") == path))
        tr = anchor.find_parent("tr") if anchor else None
        if tr:
            cells = tr.find_all("td", recursive=False)
            # Baca judul kolom pada tabel yang sama. Posisi kolom dapat berubah.
            table = tr.find_parent("table")
            header_row = table.find("tr") if table else None
            headers = [h.get_text(" ", strip=True).lower() for h in header_row.find_all(["th", "td"], recursive=False)] if header_row else []
            def cell_for(*names):
                for j, title in enumerate(headers):
                    if any(n in title for n in names) and j < len(cells):
                        return cells[j].get_text(" ", strip=True)
                return ""
            price = cell_for("price")
            day = cell_for("%chg", "% chg", "daily", "day %")
            month = cell_for("monthly", "month %")
            year = cell_for("yearly", "year %")
            date = cell_for("date")
            if price and day and month:
                row["Latest Price"] = clean_num(price)
                row["Day %"] = clean_num(day)
                row["Month %"] = clean_num(month)
                row["Year %"] = clean_num(year) if "%" in year else ""
                parsed = quote_date(date)
                row["Waktu sumber"] = parsed.isoformat() if parsed else ""
                # Hilangkan nama instrumen; pertahankan satuan sebagaimana tampak di halaman.
                first = cells[0].get_text(" ", strip=True)
                row["Unit"] = first.replace(anchor.get_text(" ", strip=True), "", 1).strip()
                row["Status"] = "Tanggal terverifikasi" if is_fresh(row["Waktu sumber"]) else "Tanggal usang/tidak terbaca"
        data[label] = row

    summaries = {}
    for label, path in NAMES.items():
        try:
            detail = fetch_html(URL + path)
            text = detail.get_text(" ", strip=True)
            live_fields = detail_market_fields(detail)
            required = ("Latest Price", "Day %", "Month %", "Year %")
            if all(live_fields.get(k) for k in required):
                detail_date = detail_update_date(text, label)
                if detail_date:
                    list_price = data[label]["Latest Price"]
                    list_date = quote_date(data[label]["Waktu sumber"])
                    data[label].update(live_fields)
                    data[label]["Waktu sumber"] = detail_date.isoformat()
                    if list_price and list_date == detail_date and abs(float(list_price) - float(live_fields["Latest Price"])) > max(0.01, float(live_fields["Latest Price"]) * 0.0001):
                        data[label]["Status"] = "Harga daftar/detail berbeda; cek sumber"
                    else:
                        if detail_date < TODAY:
                            data[label]["Status"] = "Kutipan terakhir " + detail_date.strftime("%d/%m/%Y") + "; belum ada harga baru"
                        else:
                            data[label]["Status"] = "Detail terverifikasi" if is_fresh(data[label]["Waktu sumber"]) else "Tanggal detail usang"
                else:
                    data[label]["Status"] = "Tanggal detail tidak terbaca; memakai daftar"
            else:
                data[label]["Status"] += "; detail tidak lengkap"
            yearly, summary = detail_fields(text, label)
            if yearly and not data[label]["Year %"] and not data[label]["Latest Price"]:
                data[label]["Year %"] = yearly
            if summary:
                summaries[label] = summary
                data[label]["Link berita"] = URL + path
        except (requests.RequestException, ValueError):
            # Angka dari halaman daftar tetap ditampilkan bila halaman detail gagal.
            pass
    if summaries:
        with ThreadPoolExecutor(max_workers=1) as pool:
            jobs = {label: pool.submit(translate_summary, summary) for label, summary in summaries.items()}
            for label, job in jobs.items():
                try:
                    data[label]["Reason"] = job.result()
                except (requests.RequestException, ValueError, KeyError):
                    data[label]["Reason"] = "Terjemahan ringkasan sumber belum berhasil. Klik ambil data untuk mencoba kembali."
                    data[label]["Status"] += "; terjemahan gagal; lihat ringkasan asli melalui Link berita"
    for label in NAMES:
        if not data[label]["Reason"]:
            data[label]["Reason"] = "Penjelasan sumber belum berhasil dibaca; periksa halaman komoditas."
            data[label]["Link berita"] = URL + NAMES[label]
    return pd.DataFrame(data.values(), columns=COLS)



def merge_auto_with_manual(existing_frame, fetched_frame):
    """Use fresh public values where available; retain prior/manual values where fetch is blank or fallback text."""
    if existing_frame is None or existing_frame.empty:
        return fetched_frame.copy()
    old = existing_frame.set_index("Komoditas")
    new = fetched_frame.copy()
    missing_tokens = {"", "—", "-", "nan", "none", "belum diambil"}
    for idx, row in new.iterrows():
        name = row["Komoditas"]
        if name not in old.index:
            continue
        for col in new.columns:
            if col == "Komoditas":
                continue
            incoming = row.get(col)
            incoming_text = str(incoming).strip().lower() if incoming is not None else ""
            is_missing = pd.isna(incoming) if not isinstance(incoming, str) else incoming_text in missing_tokens
            if col == "Reason" and isinstance(incoming, str) and "belum berhasil dibaca" in incoming.lower():
                is_missing = True
            if is_missing:
                previous = old.at[name, col] if col in old.columns else None
                if previous is not None and not pd.isna(previous) and str(previous).strip().lower() not in missing_tokens:
                    new.at[idx, col] = previous
    return new


HBA_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

def default_hba_frame():
    """Initial editable 2026 HBA values transcribed from the user's reference table."""
    rows = [
        ["HBA 1", "Periode I", 72.23, 73.96, 71.29, 72.28, 79.56, 84.53, 90.94, 93.27, 95.05, 90.60, 97.85, 103.40],
        ["HBA 1", "Periode II", 71.61, 71.74, 71.55, 77.71, 80.34, 88.40, 89.90, 96.92, 93.94, 93.62, 100.11, float("nan")],
        ["HBA 2", "Periode I", 47.05, 48.21, 47.64, 49.99, 55.66, 58.81, 62.59, 65.48, 65.06, 63.45, 69.28, 75.52],
        ["HBA 2", "Periode II", 48.39, 47.34, 48.32, 52.84, 57.61, 60.19, 63.25, 65.81, 63.17, 66.10, 72.65, float("nan")],
        ["HBA 3", "Periode I", 35.13, 35.83, 34.25, 35.23, 38.76, 40.32, 41.91, 45.27, 44.15, 43.84, 46.64, 51.57],
        ["HBA 3", "Periode II", 35.38, 33.85, 34.25, 38.30, 39.35, 41.19, 45.08, 45.34, 44.53, 45.53, 50.05, float("nan")],
    ]
    return pd.DataFrame(rows, columns=["Coal", "Periode"] + HBA_MONTHS)

def merge_hba_records_into_frame(base_frame, records):
    """Overlay non-empty ESDM values; keep manually entered values if a source value is absent."""
    merged = base_frame.copy()
    for rec in records:
        period = rec.get("period")
        month_index = int(rec.get("month", 0)) - 1
        if period not in ("Periode I", "Periode II") or not 0 <= month_index < 12:
            continue
        month = HBA_MONTHS[month_index]
        row_mask = (merged["Coal"] == "HBA 1") & (merged["Periode"] == period)
        for label in ("HBA 1", "HBA 2", "HBA 3"):
            value = rec.get(label)
            row_mask = (merged["Coal"] == label) & (merged["Periode"] == period)
            if value is not None and pd.notna(value):
                merged.loc[row_mask, month] = float(value)
    return merged


def dashboard_manual_backup():
    """Export every editable dashboard table to one portable JSON backup."""
    def records_clean(frame):
        clean = frame.copy()
        clean = clean.where(pd.notna(clean), None)
        return clean.to_dict(orient="records")
    payload = {
        "format": "commodity_dashboard_manual_backup_v1",
        "commodity": records_clean(st.session_state.frame),
        "icp": records_clean(st.session_state.icp_monthly),
        "hba": records_clean(st.session_state.hba_manual_frame),
        "icp_year": int(st.session_state.get("icp_year_value", TODAY.year)),
        "hba_year": int(st.session_state.get("hba_checked_year", TODAY.year)),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")


def restore_dashboard_manual_backup(raw_bytes):
    """Validate and restore all manual tables from a dashboard JSON backup."""
    payload = json.loads(raw_bytes.decode("utf-8-sig"))
    if payload.get("format") != "commodity_dashboard_manual_backup_v1":
        raise ValueError("Format file bukan backup dashboard komoditas.")
    commodity = pd.DataFrame(payload.get("commodity", []))
    icp = pd.DataFrame(payload.get("icp", []))
    hba = pd.DataFrame(payload.get("hba", []))
    if list(commodity.columns) != COLS or set(commodity["Komoditas"]) != set(NAMES):
        raise ValueError("Struktur tabel komoditas tidak sesuai.")
    icp_required = ["Crude", "Notes"] + MONTHS
    if list(icp.columns) != icp_required or len(icp) < 1:
        raise ValueError("Struktur tabel ICP tidak sesuai.")
    hba_required = ["Coal", "Periode"] + HBA_MONTHS
    if list(hba.columns) != hba_required or len(hba) != 6:
        raise ValueError("Struktur tabel HBA tidak sesuai.")
    if set(hba["Coal"]) != {"HBA 1", "HBA 2", "HBA 3"} or set(hba["Periode"]) != {"Periode I", "Periode II"}:
        raise ValueError("Baris HBA harus berisi HBA 1–3 dan Periode I–II.")
    st.session_state.frame = commodity[COLS].copy()
    st.session_state.icp_monthly = icp[icp_required].copy()
    st.session_state.hba_manual_frame = hba[hba_required].copy()
    st.session_state.icp_year_value = int(payload.get("icp_year", TODAY.year))
    st.session_state.hba_checked_year = int(payload.get("hba_year", TODAY.year))
    st.session_state.editor_revision = st.session_state.get("editor_revision", 0) + 1
    st.session_state.icp_revision = st.session_state.get("icp_revision", 0) + 1
    st.session_state.hba_editor_revision = st.session_state.get("hba_editor_revision", 0) + 1

HBA_INDEX = "https://jdih.esdm.go.id/dokumen/index?DokumenSearch%5Bjudul%5D=Harga+Mineral+Logam+Acuan+dan+Harga+Batubara+Acuan&page=1&per-page=100"

def parse_hba_pdf(pdf_bytes):
    reader = PdfReader(BytesIO(pdf_bytes))
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    period_match = re.search(r"PERIODE\s+(PERTAMA|KEDUA)\s+BULAN\s+([A-Z]+)\s+TAHUN\s+(20\d{2})", text, re.I)
    if not period_match:
        return None
    period = "Periode I" if period_match.group(1).upper() == "PERTAMA" else "Periode II"
    month_name = period_match.group(2).title()
    month_map = {m.upper(): i for i, m in enumerate(["Januari", "Februari", "Maret", "April", "Mei", "Juni", "Juli", "Agustus", "September", "Oktober", "November", "Desember"], 1)}
    month = month_map.get(month_name.upper())
    if not month:
        return None
    year = int(period_match.group(3))
    values = {}
    patterns = {
        "HBA 1": r"(?:Batubara|Batu Bara)\s*I\s*\(\s*5\.300\s*(?:GAR|kcal/kg GAR)?[^)]*\)\s*USD\s*/\s*ton\s*([0-9.,]+)",
        "HBA 2": r"(?:Batubara|Batu Bara)\s*II\s*\(\s*4\.100\s*(?:GAR|kcal/kg GAR)?[^)]*\)\s*USD\s*/\s*ton\s*([0-9.,]+)",
        "HBA 3": r"(?:Batubara|Batu Bara)\s*III\s*\(\s*3\.400\s*(?:GAR|kcal/kg GAR)?[^)]*\)\s*USD\s*/\s*ton\s*([0-9.,]+)",
    }
    # PDF extraction may separate the table cells; fallback to the known row labels followed by the next numeric token.
    for label, pattern in patterns.items():
        match = re.search(pattern, text, re.I | re.S)
        if not match:
            label_pattern = {"HBA 1": r"Batubara\s*I\s*\(\s*5\.300", "HBA 2": r"Batubara\s*II\s*\(\s*4\.100", "HBA 3": r"Batubara\s*III\s*\(\s*3\.400"}[label]
            row = re.search(label_pattern + r".{0,350}?([0-9]{1,3},[0-9]{2})", text, re.I | re.S)
            match = row
        if match:
            raw = match.group(1).replace(".", "").replace(",", ".")
            try: values[label] = float(raw)
            except ValueError: pass
    if len(values) != 3:
        return None
    return {"year": year, "month": month, "period": period, **values}

@st.cache_data(ttl=21600, show_spinner=False)
def fetch_esdm_hba(year):
    response = requests.get(HBA_INDEX, headers=HEADERS, timeout=25)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    links = []
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"]
        if "/dokumen/download" in href and "pdf" in href.lower():
            url = href if href.startswith("http") else "https://jdih.esdm.go.id" + href
            if url not in links: links.append(url)
    records = []
    for url in links[:100]:
        try:
            pdf_response = requests.get(url, headers=HEADERS, timeout=25)
            pdf_response.raise_for_status()
            record = parse_hba_pdf(pdf_response.content)
            if record and record["year"] == int(year):
                record["source"] = url
                records.append(record)
        except Exception:
            continue
    # Keep the most recently published document if the index contains duplicate links.
    unique = {}
    for record in records:
        unique[(record["month"], record["period"])] = record
    return list(unique.values())

def make_hba_frame(records, year):
    rows = []
    lookup = {(r["month"], r["period"], key): r.get(key) for r in records for key in ("HBA 1", "HBA 2", "HBA 3")}
    for label in ("HBA 1", "HBA 2", "HBA 3"):
        for period in ("Periode I", "Periode II"):
            row = {"Coal": label, "Periode": period}
            for idx, month in enumerate(HBA_MONTHS, 1): row[month] = lookup.get((idx, period, label), float("nan"))
            rows.append(row)
    return pd.DataFrame(rows, columns=["Coal", "Periode"] + HBA_MONTHS)


def fmt(value, signed=False):
    try:
        number = float(str(value).replace(",", ""))
        return f"{number:+.2f}%" if signed else f"{number:,.2f}"
    except (TypeError, ValueError):
        return "—"


def fmt_price(value, commodity):
    try:
        digits = {"Nikel": 2, "Brent Oil": 3, "Coal": 2, "Natural Gas": 4}[commodity]
        return f"{float(str(value).replace(',', '')):,.{digits}f}"
    except (TypeError, ValueError, KeyError):
        return "—"


def fmt_range(value, commodity):
    try:
        return f"{float(str(value).replace(',', '')):,.{3 if commodity == 'Natural Gas' else 2}f}"
    except (TypeError, ValueError):
        return "—"



first_load = "frame" not in st.session_state
if first_load:
    st.session_state.frame = pd.DataFrame([{
        "Komoditas": name, "Latest Price": "", "Unit": "", "Day %": "", "Month %": "", "Year %": "",
        "Low 1Y": "", "High 1Y": "", "Tanggal Low": "", "Tanggal High": "",
        "Reason": "", "Link berita": "", "Waktu sumber": "", "Acuan rentang": "TE 1 Year · input manual", "Tanggal cek Low-High": "", "Status": "Belum diambil"
    } for name in NAMES], columns=COLS)
    st.session_state.editor_revision = 0
    st.session_state.auto_reason = {}
for date_field in ("Tanggal Low", "Tanggal High"):
    if date_field not in st.session_state.frame.columns:
        st.session_state.frame[date_field] = ""
if "editor_revision" not in st.session_state:
    st.session_state.editor_revision = 0
if "auto_reason" not in st.session_state:
    st.session_state.auto_reason = {}

# Read public commodity prices on first load; manual refresh is available in settings below.
if first_load:
    try:
        new = collect_public()
        st.session_state.frame = merge_auto_with_manual(st.session_state.frame, new)
        st.session_state.last_refresh = datetime.now(ZoneInfo("Asia/Jakarta")).strftime("%d/%m/%Y %H:%M GMT+7")
    except (requests.RequestException, ValueError):
        pass
updated = st.session_state.get("last_refresh", "belum dibaca")

# ICP values and HBA records are initialized before drawing the report.
if "icp_monthly" not in st.session_state:
    initial_icp = pd.DataFrame([
        {"Crude": "Lalang", "Notes": "Ref. untuk debitur a.n ITA", **dict(zip(MONTHS[:8], [67.67,72.43,105.28,121.72,109.84,87.97,85.48,93.15]))},
        {"Crude": "Pendalian", "Notes": "Ref. untuk debitur a.n APG West Kampar", **dict(zip(MONTHS[:8], [65.47,70.23,103.08,119.52,107.64,85.77,83.28,90.95]))}
    ])
    for month in MONTHS[8:]:
        initial_icp[month] = float("nan")
    st.session_state.icp_monthly = initial_icp
if "hba_records" not in st.session_state:
    st.session_state.hba_records = []
if "hba_checked_year" not in st.session_state:
    st.session_state.hba_checked_year = int(TODAY.year)
if "hba_manual_frame" not in st.session_state:
    st.session_state.hba_manual_frame = default_hba_frame()
if "hba_editor_revision" not in st.session_state:
    st.session_state.hba_editor_revision = 0
if st.session_state.get("hba_autoload_year") != int(TODAY.year):
    try:
        fetched = fetch_esdm_hba(int(TODAY.year))
        st.session_state.hba_records = fetched
        st.session_state.hba_manual_frame = merge_hba_records_into_frame(
            st.session_state.hba_manual_frame, fetched
        )
        st.session_state.hba_checked_year = int(TODAY.year)
        st.session_state.hba_autoload_year = int(TODAY.year)
    except requests.RequestException:
        # Keep the editable reference values available even when JDIH cannot be reached.
        st.session_state.hba_autoload_year = int(TODAY.year)

# Show the finished dashboard immediately, matching the supplied reference layout.
report_frame = st.session_state.frame.copy()
report_icp_year = int(st.session_state.get("icp_year_value", TODAY.year))
report_hba_year = int(st.session_state.hba_checked_year)
report_icp = report_icp_monthly = st.session_state.icp_monthly.copy()
report_selected_months = [month for month in MONTHS
    if (pd.to_numeric(report_icp[month], errors="coerce") > 0).any()]
report_icp = report_icp[["Crude", "Notes"] + report_selected_months]
report_hba = st.session_state.hba_manual_frame.copy()
st.markdown("<style>.block-container{padding-top:1rem;padding-bottom:1rem;max-width:100%}</style>", unsafe_allow_html=True)
st.markdown(preview(report_frame, report_icp_year, report_icp, updated, report_hba, report_hba_year),
            unsafe_allow_html=True)

# Editing and maintenance tools are kept below the report and collapsed by default.
with st.expander("⚙️ Pengaturan, pembaruan data, dan edit laporan"):
    st.caption("Data otomatis tetap menjadi sumber utama. Buka bagian ini untuk mengambil ulang data dan melengkapi hanya kolom yang belum terbaca atau perlu dikoreksi secara manual (harga, persentase, Low–High, Reason, ICP, dan HBA).")
    if st.button("🔄 Ambil ulang harga komoditas dari halaman publik", key="refresh_commodity_settings"):
        old = st.session_state.frame.set_index("Komoditas")
        try:
            new = collect_public()
            new = merge_auto_with_manual(old.reset_index(), new)
            for i, record in new.iterrows():
                label = record["Komoditas"]
                for field in ("Low 1Y", "High 1Y", "Tanggal Low", "Tanggal High", "Acuan rentang", "Tanggal cek Low-High"):
                    if field in old.columns and str(old.at[label, field]).strip() not in ("", "nan", "None"):
                        new.at[i, field] = old.at[label, field]
            st.session_state.frame = new
            st.session_state.last_refresh = datetime.now(ZoneInfo("Asia/Jakarta")).strftime("%d/%m/%Y %H:%M GMT+7")
            st.rerun()
        except (requests.RequestException, ValueError) as exc:
            st.warning(f"Halaman publik tidak dapat dibaca sekarang: {exc}")

    with st.expander("✏️ Edit manual seluruh harga komoditas, persentase, Low–High, dan Reason"):
        st.caption("Pengambilan data publik tetap berjalan otomatis. Gunakan tabel ini sebagai pelengkap: isi sel yang kosong atau koreksi nilai yang perlu diperbaiki. Saat mengambil data ulang, nilai baru dari sumber publik akan diperbarui; jika sumber tidak mengembalikan nilai untuk suatu kolom, isian sebelumnya dipertahankan. Kolom Komoditas tetap dikunci.")
        edited = st.data_editor(
            st.session_state.frame.copy(deep=True),
            hide_index=True,
            use_container_width=True,
            num_rows="fixed",
            disabled=["Komoditas"],
            column_config={
                "Komoditas": st.column_config.TextColumn("Komoditas"),
                "Latest Price": st.column_config.TextColumn("Latest Price"),
                "Unit": st.column_config.TextColumn("Unit"),
                "Day %": st.column_config.TextColumn("Day %"),
                "Month %": st.column_config.TextColumn("Month %"),
                "Year %": st.column_config.TextColumn("Year %"),
                "Low 1Y": st.column_config.TextColumn("Low 1Y"),
                "High 1Y": st.column_config.TextColumn("High 1Y"),
                "Tanggal Low": st.column_config.TextColumn("Tanggal Low (YYYY-MM-DD)"),
                "Tanggal High": st.column_config.TextColumn("Tanggal High (YYYY-MM-DD)"),
                "Reason": st.column_config.TextColumn("Reason", width="large"),
                "Link berita": st.column_config.LinkColumn("Link berita"),
                "Waktu sumber": st.column_config.TextColumn("Waktu sumber"),
                "Acuan rentang": st.column_config.TextColumn("Acuan rentang"),
                "Tanggal cek Low-High": st.column_config.TextColumn("Tanggal cek Low-High (YYYY-MM-DD)"),
                "Status": st.column_config.TextColumn("Status"),
            },
            key=f"commodity_editor_{st.session_state.editor_revision}",
        )
        st.session_state.frame = edited.copy()
        st.caption("Angka persentase diisi tanpa tanda % (contoh: -0.45). Untuk harga dan Low–High, masukkan angka saja; unit ditulis di kolom Unit.")

    if "icp_revision" not in st.session_state:
        st.session_state.icp_revision = 0
    with st.expander("✏️ Edit ICP per bulan (tambah/hapus jenis crude juga bisa)"):
        icp_year = st.number_input("Tahun ICP", min_value=2000, max_value=2100,
                                  value=int(st.session_state.get("icp_year_value", report_icp_year)),
                                  step=1, key="icp_year_manual")
        st.session_state.icp_year_value = int(icp_year)
        st.caption("Data ICP dapat dilengkapi atau dikoreksi manual jika publikasi bulanan belum tersedia/terbaca. Edit harga per bulan, nama crude, dan keterangan; pilih Tambah baris untuk jenis crude tambahan.")
        icp_edited = st.data_editor(
            st.session_state.icp_monthly.copy(deep=True),
            hide_index=True,
            use_container_width=True,
            num_rows="dynamic",
            column_config={
                "Crude": st.column_config.TextColumn("Crude", required=True),
                "Notes": st.column_config.TextColumn("Keterangan", width="large"),
                **{month: st.column_config.NumberColumn(month, min_value=0.0, format="%.2f") for month in MONTHS}
            },
            key=f"icp_editor_{st.session_state.icp_revision}",
        )
        st.session_state.icp_monthly = icp_edited.copy()
        st.download_button("⬇️ Unduh CSV ICP", icp_edited.to_csv(index=False).encode("utf-8-sig"), "icp_bulanan.csv", "text/csv")
        icp_upload = st.file_uploader("Unggah CSV ICP", type=["csv"], key="icp_upload")
        if icp_upload is not None and st.button("Terapkan CSV ICP", key="apply_icp_csv"):
            try:
                restored_icp = pd.read_csv(BytesIO(icp_upload.getvalue()))
                required = ["Crude", "Notes"] + MONTHS
                if list(restored_icp.columns) != required or len(restored_icp) < 1:
                    raise ValueError("Kolom CSV harus Crude, Notes, Jan–Dec.")
                for month in MONTHS:
                    restored_icp[month] = pd.to_numeric(restored_icp[month], errors="coerce")
                    if (restored_icp[month].dropna() < 0).any():
                        raise ValueError("Harga ICP tidak boleh negatif.")
                st.session_state.icp_monthly = restored_icp[required]
                st.session_state.icp_revision += 1
                st.rerun()
            except (ValueError, KeyError, TypeError) as exc:
                st.error(f"CSV ICP tidak dapat dipakai: {exc}")

    with st.expander("⛏️ Harga Batu Bara Acuan (HBA) – ESDM", expanded=True):
        hba_year = st.number_input("Tahun HBA", min_value=2020, max_value=2100,
                                  value=report_hba_year, step=1, key="hba_year_input")
        st.caption("Data otomatis dari keputusan ESDM tetap diutamakan. Jika ada periode/bulan yang belum terbaca, isi sel tersebut secara manual. Nilai yang berhasil diambil dari ESDM akan diperbarui, sedangkan sel yang tidak tersedia tetap mempertahankan isian sebelumnya.")
        if st.button("🔄 Ambil / perbarui HBA dari ESDM", key="fetch_hba"):
            try:
                with st.spinner("Membaca keputusan HBA dari JDIH Kementerian ESDM..."):
                    fetched = fetch_esdm_hba(int(hba_year))
                    st.session_state.hba_records = fetched
                    st.session_state.hba_checked_year = int(hba_year)
                    if int(hba_year) == int(TODAY.year):
                        st.session_state.hba_manual_frame = merge_hba_records_into_frame(
                            st.session_state.hba_manual_frame, fetched
                        )
                if fetched:
                    st.success(f"Berhasil membaca {len(fetched)} penetapan periode HBA dari JDIH ESDM.")
                else:
                    st.warning("Dokumen HBA belum berhasil dibaca dari JDIH. Anda tetap dapat mengisi tabel secara manual.")
                st.rerun()
            except requests.RequestException as exc:
                st.warning(f"Sumber JDIH ESDM belum dapat diakses: {exc}. Anda tetap dapat mengisi tabel secara manual.")

        hba_edit = st.data_editor(
            st.session_state.hba_manual_frame.copy(deep=True),
            hide_index=True,
            use_container_width=True,
            num_rows="fixed",
            disabled=["Coal", "Periode"],
            column_config={
                "Coal": st.column_config.TextColumn("Coal"),
                "Periode": st.column_config.TextColumn("Periode"),
                **{m: st.column_config.NumberColumn(m, min_value=0.0, format="%.2f") for m in HBA_MONTHS}
            },
            key=f"hba_manual_editor_{st.session_state.hba_editor_revision}",
        )
        st.session_state.hba_manual_frame = hba_edit.copy()
        st.caption("Cara mengisi: klik sel bulan yang masih kosong/—, masukkan harga USD/ton, lalu tekan Enter. Perubahan langsung digunakan pada tabel laporan di atas setelah aplikasi memuat ulang.")
        col_a, col_b = st.columns(2)
        with col_a:
            st.download_button("⬇️ Unduh data HBA (CSV)",
                               hba_edit.to_csv(index=False).encode("utf-8-sig"),
                               f"hba_manual_{int(hba_year)}.csv", "text/csv")
        with col_b:
            hba_upload = st.file_uploader("Unggah CSV HBA untuk memulihkan / menambah data", type=["csv"], key="hba_csv_upload")
            if hba_upload is not None and st.button("Terapkan CSV HBA", key="apply_hba_csv"):
                try:
                    restored_hba = pd.read_csv(BytesIO(hba_upload.getvalue()))
                    expected = ["Coal", "Periode"] + HBA_MONTHS
                    if list(restored_hba.columns) != expected or len(restored_hba) != 6:
                        raise ValueError("Format CSV harus berasal dari tombol Unduh data HBA.")
                    if set(restored_hba["Coal"]) != {"HBA 1", "HBA 2", "HBA 3"} or set(restored_hba["Periode"]) != {"Periode I", "Periode II"}:
                        raise ValueError("Baris HBA 1–3 dan Periode I–II tidak sesuai.")
                    for month in HBA_MONTHS:
                        restored_hba[month] = pd.to_numeric(restored_hba[month], errors="coerce")
                        if (restored_hba[month].dropna() < 0).any():
                            raise ValueError("Harga HBA tidak boleh negatif.")
                    st.session_state.hba_manual_frame = restored_hba[expected]
                    st.session_state.hba_editor_revision += 1
                    st.rerun()
                except (ValueError, KeyError, TypeError) as exc:
                    st.error(f"CSV HBA tidak dapat dipakai: {exc}")

    with st.expander("💾 Backup / pulihkan seluruh input manual"):
        st.caption("Simpan satu file backup untuk seluruh isian: harga komoditas, persentase perubahan, Low–High, tanggal, Reason, ICP, dan HBA. Gunakan file ini untuk memulihkan isian setelah deployment atau sesi baru.")
        st.download_button(
            "⬇️ Unduh backup seluruh dashboard (JSON)",
            dashboard_manual_backup(),
            "backup_dashboard_komoditas.json",
            "application/json",
            key="download_full_dashboard_backup",
        )
        full_backup_upload = st.file_uploader("Unggah backup dashboard (JSON)", type=["json"], key="full_dashboard_backup_upload")
        if full_backup_upload is not None and st.button("Pulihkan seluruh input dari backup", key="restore_full_dashboard_backup"):
            try:
                restore_dashboard_manual_backup(full_backup_upload.getvalue())
                st.success("Seluruh input manual berhasil dipulihkan.")
                st.rerun()
            except (ValueError, KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                st.error(f"Backup tidak dapat dipulihkan: {exc}")

    with st.expander("💾 Simpan / pulihkan Low–High saja (opsional)"):
        st.download_button("Unduh pengaturan Low–High", export_ranges(st.session_state.frame),
                           "low_high_te.json", "application/json")
        uploaded = st.file_uploader("Unggah pengaturan Low–High", type=["json"], key="range_json_upload")
        if uploaded is not None and st.button("Terapkan pengaturan Low–High", key="apply_range_json"):
            try:
                records = json.loads(uploaded.getvalue().decode("utf-8-sig"))
                restored = restore_ranges(st.session_state.frame, records)
                st.session_state.frame = restored
                st.session_state.editor_revision += 1
                st.rerun()
            except (ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
                st.error(f"Pengaturan tidak dapat dipakai: {exc}")

    st.download_button("⬇️ Unduh PNG", png(report_frame, report_icp_year, report_icp, updated, report_hba, report_hba_year),
                       "komoditas_laporan.png", "image/png")
    st.download_button("⬇️ Unduh CSV komoditas", report_frame.to_csv(index=False).encode("utf-8-sig"),
                       "komoditas.csv", "text/csv")

with st.expander("Sumber dan status pembacaan"):
    st.dataframe(report_frame[["Komoditas", "Waktu sumber", "Tanggal cek Low-High", "Acuan rentang", "Status", "Link berita"]],
                 hide_index=True, use_container_width=True)
