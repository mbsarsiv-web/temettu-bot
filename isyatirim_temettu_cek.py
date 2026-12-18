import re
import time
import sys
import os
import json
from datetime import datetime, timezone
from io import StringIO, BytesIO
import requests
import pandas as pd

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

BASE_URL = "https://www.isyatirim.com.tr/tr-tr/analiz/hisse/Sayfalar/sirket-karti.aspx?hisse={}"
LIST_URL = "https://www.isyatirim.com.tr/tr-tr/analiz/hisse/Sayfalar/sirket-karti.aspx?hisse=AYGAZ"
API_URL = "https://www.isyatirim.com.tr/_layouts/15/IsYatirim.Website/StockInfo/CompanyInfoAjax.aspx/GetSermayeArttirimlari"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive"
}

REQUEST_DELAY = 0.5
RETRY_COUNT = 5
RETRY_WAIT = 3.0

# ===== AYARLAR =====
# Bedelsiz/bölünme oranı (%) bu değerin altındaysa fiyat düzeltmesi artığı sayılır ve yok sayılır.
MIN_BEDELSIZ_ORAN = 1.0
# False: Yahoo başarıyla yanıt verip bölünme bulamazsa İş Yatırım yedeğine GİDİLMEZ (gereksiz istek yok).
# True : eski davranış (Yahoo boş dönerse her hisse için İş Yatırım'a da sorulur).
ISY_YEDEK_BOS_SONUCTA = False
# Ana tur bittikten sonra başarısız hisseler için kaç tekrar turu yapılacağı ve tur öncesi bekleme (sn)
TEKRAR_TUR = 2
TEKRAR_BEKLEME = 45
TEKRAR_ISTEK_ARASI = 1.5
# Başarısız hisse oranı bunu aşarsa (site toptan engelliyor demektir) yükleme İPTAL edilir, Drive'daki eski dosya kalır.
MAX_BASARISIZ_ORAN = 0.15
# Eski CSV indirilemediği için korunamayan başarısız hisse oranı bunu aşarsa yükleme İPTAL edilir.
MAX_KORUNAMAYAN_ORAN = 0.02
# Hisse listesi eski CSV'deki hisse sayısının bu oranından azsa (veya mutlak alt sınırın altındaysa) yükleme İPTAL edilir.
MIN_HISSE_ORANI = 0.90
MIN_HISSE_SAYISI = 300

# Yenilikler penceresinin okuduğu dosya (depo kök dizinine yazılır, workflow commit eder)
GUNCELLEME_DOSYASI = "guncelleme.json"


def get_session():
    s = requests.Session()
    s.headers.update(HEADERS)
    return s

def fetch_with_retry(session, url, method="GET", json_payload=None, extra_headers=None, retries=RETRY_COUNT, wait=RETRY_WAIT):
    for attempt in range(1, retries + 1):
        try:
            req_headers = session.headers.copy()
            if extra_headers: req_headers.update(extra_headers)
            if method == "POST": resp = session.post(url, json=json_payload, headers=req_headers, timeout=30)
            else: resp = session.get(url, headers=req_headers, timeout=30)
            if resp.status_code == 200: return resp.text
        except Exception: pass
        time.sleep(wait)
    return None

def fetch_api_data(session, tanim_kodu):
    payload = {"hisseKodu": "", "hisseTanimKodu": tanim_kodu, "yil": 0, "zaman": "HEPSI", "endeksKodu": "09", "sektorKodu": ""}
    api_headers = {"Accept": "application/json", "X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json; charset=utf-8"}
    res_text = fetch_with_retry(session, API_URL, method="POST", json_payload=payload, extra_headers=api_headers)
    if not res_text: return []
    try:
        js = json.loads(res_text)
        data = js.get("value") or js.get("d") or js
        if isinstance(data, str): data = json.loads(data)
        if isinstance(data, list): return data
        for k in data:
            if isinstance(data[k], list): return data[k]
    except Exception: pass
    return []

def parse_date_to_yyyymmdd(val):
    if pd.isna(val) or not val: return "9999-99-99"
    s = str(val).strip()
    m = re.search(r'Date\(([-0-9]+)\)', s)
    if m: return time.strftime('%Y-%m-%d', time.gmtime(int(m.group(1))/1000))
    # YYYY-MM-DD (ör. 2024-03-15 veya 2024-03-15 00:00:00)
    m_iso = re.search(r'\b(\d{4})-(\d{2})-(\d{2})\b', s)
    if m_iso: return f"{m_iso.group(1)}-{m_iso.group(2)}-{m_iso.group(3)}"
    m2 = re.search(r'(\d{2})[\./-](\d{2})[\./-](\d{4})', s)
    if m2: return f"{m2.group(3)}-{m2.group(2)}-{m2.group(1)}"
    return "9999-99-99"

def format_olay_tarihi(date_str, yil):
    """Geçerli bir YYYY-MM-DD tarihi varsa onu, yoksa sadece yılı döndürür."""
    s = str(date_str) if date_str is not None else ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) and not s.startswith("9999"):
        return s
    return str(yil)

def format_olay_degeri(val):
    return f"{float(val):.6f}".rstrip("0").rstrip(".")

def olaylar_df_olustur(events):
    """
    Tarihli olayları (T=temettü hisse başı TL, B=bedelsiz %) Kod+Yil bazında tek metne çevirir.
    Biçim: TARIH:TIP:DEGER|TARIH:TIP:DEGER   (tarih bilinmiyorsa sadece yıl yazılır)
    Örnek: 2024-03-15:T:0.5773|2024-07-01:B:1000
    """
    if not events:
        return pd.DataFrame(columns=["Kod", "Yil", "Olaylar"])
    sirali = sorted(events, key=lambda x: (x["Kod"], x["Yil"], x["Tarih"], 0 if x["Tip"] == "T" else 1))
    gruplar = {}
    for e in sirali:
        gruplar.setdefault((e["Kod"], e["Yil"]), []).append(
            f"{e['Tarih']}:{e['Tip']}:{format_olay_degeri(e['Deger'])}"
        )
    rows = [{"Kod": k[0], "Yil": k[1], "Olaylar": "|".join(v)} for k, v in gruplar.items()]
    return pd.DataFrame(rows)

def fetch_splits_yahoo(kod, deneme=2):
    """
    Döndürür: (bolunme_listesi, durum)
      durum = "ok"   -> Yahoo başarıyla yanıt verdi (bölünme listesi boş olsa bile güvenilir)
              "yok"  -> Yahoo bu hisseyi tanımıyor (404 / sonuç yok)
              "hata" -> ağ/sunucu hatası, sonuç güvenilir değil
    """
    url = f"https://query2.finance.yahoo.com/v8/finance/chart/{kod}.IS?interval=1mo&range=max&events=split"
    headers = {"User-Agent": "Mozilla/5.0"}
    for attempt in range(1, deneme + 1):
        try:
            resp = requests.get(url, headers=headers, timeout=10)
        except Exception:
            time.sleep(2 * attempt)
            continue
        if resp.status_code == 404:
            return [], "yok"
        if resp.status_code != 200:
            time.sleep(2 * attempt)
            continue
        try:
            js = resp.json()
        except Exception:
            time.sleep(2 * attempt)
            continue

        splits = []
        res = (js.get("chart") or {}).get("result") or []
        if not res:
            return [], "yok"
        events = res[0].get("events") or {}
        split_events = events.get("splits") or {}
        for ts, split_data in split_events.items():
            num = split_data.get("numerator", 1.0)
            den = split_data.get("denominator", 1.0)
            if den > 0 and num > den:
                b_oran = ((num / den) - 1.0) * 100
                if b_oran < MIN_BEDELSIZ_ORAN:
                    continue  # fiyat düzeltmesi artığı, bedelsiz değil
                yil = str(time.gmtime(int(ts)).tm_year)
                exact_date = time.strftime('%Y-%m-%d', time.gmtime(int(ts)))
                splits.append({"Kod": kod, "Yil": yil, "Bedelsiz_Oran": b_oran, "Split_Date": exact_date})
                print(f" >>> BİLGİ: [YF] {kod} için {yil} yılında %{b_oran:.1f} bedelsiz yakalandı!")
        return splits, "ok"
    return [], "hata"

def fetch_stock_splits_isyatirim(session, kod):
    """Döndürür: (bolunme_listesi, cevap_alindi). cevap_alindi=False ise sonuç güvenilir değil (istekler başarısız)."""
    splits = []
    cevap_alindi = False
    ardisik_hata = 0
    for tk in ["", "01", "02", "03", "04"]:
        payload = {"hisseKodu": kod, "hisseTanimKodu": tk, "yil": 0, "zaman": "HEPSI", "endeksKodu": "09", "sektorKodu": ""}
        api_headers = {"Accept": "application/json", "X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json; charset=utf-8"}
        res = fetch_with_retry(session, API_URL, method="POST", json_payload=payload, extra_headers=api_headers)
        if not res:
            ardisik_hata += 1
            if ardisik_hata >= 2:
                break  # site yanıt vermiyor, boşuna beklemeyelim
            continue
        ardisik_hata = 0
        cevap_alindi = True
        try:
            js = json.loads(res)
            data = js.get("value") or js.get("d") or js
            if isinstance(data, str): data = json.loads(data)
            rows = data if isinstance(data, list) else (data[list(data.keys())[0]] if isinstance(data, dict) else [])
            found = False
            for satir in rows:
                tarih = satir.get("SHHE_TARIH") or satir.get("TARIH") or ""
                if not tarih:
                    for k, v in satir.items():
                        if "TARIH" in str(k).upper().replace('İ', 'I'): tarih = v; break
                b_oran = 0.0
                for k, v in satir.items():
                    k_upper = str(k).upper().replace('İ', 'I')
                    if "ORAN" in k_upper and ("BEDELS" in k_upper or "BDLSZ" in k_upper or "IK" in k_upper):
                        if "NAKIT" not in k_upper and "BEDELLI" not in k_upper:
                            val = parse_turkce_sayi(v)
                            if val > 0: b_oran += val
                if tarih and b_oran >= MIN_BEDELSIZ_ORAN:
                    yil = get_mantiki_yil(tarih)
                    exact_date = parse_date_to_yyyymmdd(tarih)
                    if yil:
                        splits.append({"Kod": kod, "Yil": yil, "Bedelsiz_Oran": b_oran, "Split_Date": exact_date})
                        found = True
            if found: return splits, True
        except Exception: pass
    return splits, cevap_alindi

def get_all_tickers(session):
    html = fetch_with_retry(session, LIST_URL)
    tickers = set()
    if html:
        pairs = re.findall(r'>([A-Z][A-Z0-9]{1,5})\s*\|\s*([^<\n]{2,60})<', html)
        for code, _name in pairs:
            if re.fullmatch(r"[A-Z][A-Z0-9]{1,5}", code.strip()): tickers.add(code.strip())
    if not tickers:
        api_data = fetch_api_data(session, "04")
        for satir in api_data:
            kod = satir.get("SHHE_HS_KOD") or satir.get("HISSE_KODU") or ""
            if not kod:
                for k, v in satir.items():
                    if "KOD" in k.upper(): kod = v; break
            if kod and isinstance(kod, str):
                kod = kod.strip().upper()
                if re.fullmatch(r"[A-Z][A-Z0-9]{1,5}", kod): tickers.add(kod)
    return sorted(list(tickers))

def find_dividend_table(html):
    try: tables = pd.read_html(StringIO(html), thousands='_', decimal='.')
    except Exception: return None
    adaylar = []
    for tbl in tables:
        joined = " ".join([str(c).lower() for c in tbl.columns])
        if "verim" in joined and "tarih" in joined: adaylar.append(tbl)
    if not adaylar: return None
    adaylar.sort(key=lambda t: len(t), reverse=True)
    return adaylar[0]

def clean_dividend_table(df, kod):
    if isinstance(df.columns, pd.MultiIndex): df.columns = ['_'.join(map(str, col)).strip() for col in df.columns]
    rename_map = {}
    for c in df.columns:
        c_str = str(c).lower().strip()
        if "dağıtma" in c_str or "dagitma" in c_str:
            if "Dagitma_Orani" not in rename_map.values(): rename_map[c] = "Dagitma_Orani"
        elif "tarih" in c_str or "dağ" in c_str or "yıl" in c_str:
            if "Dagitim_Tarihi" not in rename_map.values(): rename_map[c] = "Dagitim_Tarihi"
        elif "verim" in c_str:
            if "Temettu_Verim_%" not in rename_map.values(): rename_map[c] = "Temettu_Verim_%"
        elif "hisse" in c_str:
            if "Hisse_Basi_TL" not in rename_map.values(): rename_map[c] = "Hisse_Basi_TL"
            
    df = df.rename(columns=rename_map)
    
    if "Dagitim_Tarihi" not in df.columns:
        for c in df.columns:
            if "tarih" in str(c).lower():
                df = df.rename(columns={c: "Dagitim_Tarihi"}); break
                
    if "Dagitim_Tarihi" not in df.columns or "Temettu_Verim_%" not in df.columns: return pd.DataFrame()
    if "Hisse_Basi_TL" not in df.columns: df["Hisse_Basi_TL"] = ""
    if "Dagitma_Orani" not in df.columns: df["Dagitma_Orani"] = ""
    
    df = df.loc[:, ~df.columns.duplicated()]
    df = df[["Dagitim_Tarihi", "Temettu_Verim_%", "Hisse_Basi_TL", "Dagitma_Orani"]].copy()
    df = df[df["Dagitim_Tarihi"].notna()].drop_duplicates()
    df.insert(0, "Kod", kod)
    return df

def parse_turkce_sayi(val):
    if pd.isna(val) or not val: return 0.0
    if isinstance(val, (int, float)): return float(val)
    s = str(val).strip()
    if not s: return 0.0
    if ',' in s and '.' in s:
        if s.rfind(',') > s.rfind('.'): s = s.replace('.', '').replace(',', '.')
        else: s = s.replace(',', '')
    elif ',' in s: s = s.replace(',', '.')
    try: return float(s)
    except ValueError: return 0.0

def get_mantiki_yil(val):
    if pd.isna(val) or not val: return None
    str_val = str(val).strip()
    m = re.search(r'Date\(([-0-9]+)\)', str_val)
    if m:
        try: return str(time.gmtime(int(m.group(1))/1000).tm_year)
        except Exception: pass
    year_match = re.search(r'\b(19[8-9]\d|20\d\d)\b', str_val)
    if year_match: return year_match.group(1)
    return None

def parse_yield(val):
    if pd.isna(val): return ""
    s = str(val).strip().replace('%', '').replace('₺', '').replace('TL', '')
    if not s or s == '-': return ""
    if ',' in s and '.' in s:
        if s.rfind(',') > s.rfind('.'): s = s.replace('.', '').replace(',', '.')
        else: s = s.replace(',', '')
    elif ',' in s: s = s.replace(',', '.')
    try: return float(s)
    except ValueError: return ""

# ===== DRIVE =====
def drive_servisi():
    service_account_info = json.loads(os.environ['GCP_SERVICE_ACCOUNT_JSON'])
    credentials = service_account.Credentials.from_service_account_info(
        service_account_info, scopes=['https://www.googleapis.com/auth/drive']
    )
    return build('drive', 'v3', credentials=credentials)

def upload_to_drive(filename):
    folder_id = os.environ['DRIVE_FOLDER_ID']
    service = drive_servisi()
    query = f"'{folder_id}' in parents and name='{filename}' and trashed=false"
    items = service.files().list(q=query, fields="files(id)").execute().get('files', [])
    media = MediaFileUpload(filename, mimetype='text/csv', resumable=True)
    if items:
        service.files().update(fileId=items[0]['id'], media_body=media).execute()
        print(f"{filename} Drive'da güncellendi.")
    else:
        service.files().create(body={'name': filename, 'parents': [folder_id]}, media_body=media, fields='id').execute()
        print(f"{filename} Drive'a yeni dosya olarak yüklendi.")

def eski_csv_indir(filename):
    """Drive'daki mevcut CSV'yi okur (başarısız hisseleri korumak için). Alınamazsa None döner."""
    try:
        folder_id = os.environ['DRIVE_FOLDER_ID']
        service = drive_servisi()
        query = f"'{folder_id}' in parents and name='{filename}' and trashed=false"
        items = service.files().list(q=query, fields="files(id)").execute().get('files', [])
        if not items:
            print("UYARI: Drive'da eski CSV bulunamadı (ilk çalıştırma olabilir).")
            return None
        request = service.files().get_media(fileId=items[0]['id'])
        buf = BytesIO()
        downloader = MediaIoBaseDownload(buf, request)
        done = False
        while not done:
            _status, done = downloader.next_chunk()
        buf.seek(0)
        df = pd.read_csv(buf, sep=";", encoding="utf-8", dtype=str, keep_default_na=False)
        if "Kod" not in df.columns:
            print("UYARI: Eski CSV beklenen biçimde değil, kullanılmayacak.")
            return None
        print(f"Eski CSV indirildi: {len(df)} satır, {df['Kod'].nunique()} hisse.")
        return df
    except Exception as e:
        print(f"UYARI: Eski CSV indirilemedi: {e}")
        return None

# ===== YENİLİKLER (guncelleme.json) =====
def olay_haritasi(df):
    """
    CSV'deki 'Olaylar' sütununu {(kod, tip, tarih): [degerler]} sözlüğüne çevirir.
    Sütun yoksa veya hiç olay yoksa None döner (karşılaştırma yapılamaz).
    """
    if df is None or "Olaylar" not in df.columns:
        return None
    harita = {}
    for kod, olay in zip(df["Kod"], df["Olaylar"]):
        olay = str(olay).strip()
        if not olay or olay.lower() == "nan":
            continue
        for parca in olay.split("|"):
            alan = parca.strip().split(":")
            if len(alan) < 3:
                continue
            try:
                deger = round(float(alan[2]), 6)
            except Exception:
                continue
            anahtar = (str(kod).strip(), alan[1].strip().upper(), alan[0].strip())
            harita.setdefault(anahtar, []).append(deger)
    for anahtar in harita:
        harita[anahtar].sort()
    return harita if harita else None

def tarih_int(t, tip):
    """'2026-12-16' -> 20261216 ; sadece yıl varsa T için 0101, B için 1231 kullanılır."""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
        return int(t.replace("-", ""))
    if re.fullmatch(r"\d{4}", t):
        return int(t) * 10000 + (101 if tip == "T" else 1231)
    return 0

def degisiklik_hesapla(eski_map, yeni_map):
    sonuc = {
        "yeni_temettu": [], "duzeltilen_temettu": [], "silinen_temettu": [],
        "yeni_bolunme": [], "duzeltilen_bolunme": [], "silinen_bolunme": []
    }
    if eski_map is None or yeni_map is None:
        return sonuc
    adlar = {"T": "temettu", "B": "bolunme"}

    for anahtar, degerler in yeni_map.items():
        kod, tip, tarih = anahtar
        if tip not in adlar:
            continue
        ti = tarih_int(tarih, tip)
        if anahtar not in eski_map:
            for d in degerler:
                sonuc["yeni_" + adlar[tip]].append([kod, ti, d])
        elif eski_map[anahtar] != degerler:
            for d in degerler:
                sonuc["duzeltilen_" + adlar[tip]].append([kod, ti, d])

    for anahtar, degerler in eski_map.items():
        kod, tip, tarih = anahtar
        if tip not in adlar:
            continue
        if anahtar not in yeni_map:
            ti = tarih_int(tarih, tip)
            for d in degerler:
                sonuc["silinen_" + adlar[tip]].append([kod, ti, d])

    for k in sonuc:
        sonuc[k].sort(key=lambda x: (x[1], x[0]))
    return sonuc

def guncelleme_yaz(old_df, df_master, tickers, final_basarisiz):
    """Eski ve yeni CSV'yi karşılaştırıp guncelleme.json dosyasını üretir."""
    simdi = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    onceki = None
    try:
        if os.path.exists(GUNCELLEME_DOSYASI):
            with open(GUNCELLEME_DOSYASI, "r", encoding="utf-8") as f:
                onceki = json.load(f).get("is_yatirim_guncelleme")
    except Exception:
        onceki = None

    eski_map = olay_haritasi(old_df)
    yeni_map = olay_haritasi(df_master)

    if eski_map is None:
        print("UYARI: Eski CSV'de karşılaştırılabilir 'Olaylar' verisi yok, değişiklik listesi boş yazılacak.")
    degisiklikler = degisiklik_hesapla(eski_map, yeni_map)

    yeni_kodlar = set(df_master["Kod"].astype(str).str.strip())
    if old_df is not None:
        eski_kodlar = set(old_df["Kod"].astype(str).str.strip())
        degisiklikler["yeni_hisse"] = sorted(yeni_kodlar - eski_kodlar)
        degisiklikler["cikan_hisse"] = sorted(eski_kodlar - yeni_kodlar)
        degisiklikler["hisse_sayisi_eski"] = len(eski_kodlar)
    else:
        degisiklikler["yeni_hisse"] = []
        degisiklikler["cikan_hisse"] = []
    degisiklikler["hisse_sayisi_yeni"] = len(yeni_kodlar)
    degisiklikler["duzeltilen_temettu"] = degisiklikler.get("duzeltilen_temettu", [])
    degisiklikler["sektor"] = []

    son_temettu = ""
    if yeni_map:
        tam_tarihler = [t for (_k, tip, t) in yeni_map.keys()
                        if tip == "T" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", t)]
        if tam_tarihler:
            y, a, g = max(tam_tarihler).split("-")
            son_temettu = f"{g}.{a}.{y}"

    cikti = {
        "degisiklikler": degisiklikler,
        "eksik_hisse_sayisi": len(final_basarisiz),
        "eksik_hisseler": list(final_basarisiz),
        "hisse_sayisi": len(yeni_kodlar),
        "is_yatirim_guncelleme": simdi,
        "onceki_guncelleme": onceki or simdi,
        "son_temettu_kaydi": son_temettu
    }

    with open(GUNCELLEME_DOSYASI, "w", encoding="utf-8") as f:
        json.dump(cikti, f, ensure_ascii=False, indent=2, sort_keys=True)
    print(f"{GUNCELLEME_DOSYASI} yazıldı: "
          f"yeni temettü {len(degisiklikler['yeni_temettu'])}, "
          f"yeni bölünme {len(degisiklikler['yeni_bolunme'])}, "
          f"eksik hisse {len(final_basarisiz)}.")

# ===== HİSSE BAŞINA ÇEKİM =====
def cek_kart(session, kod):
    """Döndürür: (temizlenmis_tablo_veya_None, basarili_mi)"""
    html = fetch_with_retry(session, BASE_URL.format(kod), method="GET")
    if not html:
        return None, False
    try:
        tbl_div = find_dividend_table(html)
        if tbl_div is None:
            return None, True  # sayfa geldi ama temettü tablosu yok (temettü vermeyen hisse)
        cleaned = clean_dividend_table(tbl_div, kod)
        return cleaned, True
    except Exception:
        return None, False

def cek_bolunme(kod, session):
    """Döndürür: (bolunme_listesi, basarili_mi)"""
    yf_splits, yf_durum = fetch_splits_yahoo(kod)
    if yf_splits:
        return yf_splits, True
    yedek_gerekli = (yf_durum != "ok") or ISY_YEDEK_BOS_SONUCTA
    if not yedek_gerekli:
        return [], True  # Yahoo güvenilir yanıt verdi: bölünme yok
    is_splits, is_ok = fetch_stock_splits_isyatirim(session, kod)
    return is_splits, (is_ok or yf_durum == "ok")

def main():
    print("Sistem başlatılıyor... (Kapsam: 1990 - Günümüz)")
    session = get_session()
    tickers = get_all_tickers(session)
    print(f"Toplam {len(tickers)} adet hisse senedi bulundu.\n")

    old_df = eski_csv_indir("bist_temettu_master.csv")

    # Hisse listesi güvenlik kontrolü
    if len(tickers) < MIN_HISSE_SAYISI:
        print(f"HATA: Hisse listesi şüpheli derecede kısa ({len(tickers)} < {MIN_HISSE_SAYISI}). Yükleme iptal edildi, Drive'daki eski dosya korunuyor.")
        sys.exit(1)
    if old_df is not None:
        eski_say = old_df["Kod"].nunique()
        if eski_say > 0 and len(tickers) < eski_say * MIN_HISSE_ORANI:
            print(f"HATA: Hisse sayısı eski dosyaya göre çok düşük ({len(tickers)} < {eski_say} x {MIN_HISSE_ORANI}). Yükleme iptal edildi.")
            sys.exit(1)

    all_rows = []
    all_extracted_splits = []
    all_dated_events = []   # Tarihli temettü (T) ve bedelsiz (B) olayları
    durum = {}              # kod -> {"kart": bool, "bolunme": bool}

    for kod in tickers:
        cleaned, kart_ok = cek_kart(session, kod)
        if cleaned is not None and not cleaned.empty:
            all_rows.append(cleaned)

        splits, bol_ok = cek_bolunme(kod, session)
        if splits:
            all_extracted_splits.extend(splits)

        durum[kod] = {"kart": kart_ok, "bolunme": bol_ok}
        time.sleep(REQUEST_DELAY)

    # ===== TEKRAR TURLARI: yalnızca başarısız olan bileşen yeniden denenir =====
    for tur in range(1, TEKRAR_TUR + 1):
        basarisiz = [k for k, d in durum.items() if not d["kart"] or not d["bolunme"]]
        if not basarisiz:
            break
        print(f"\n[TEKRAR {tur}/{TEKRAR_TUR}] {len(basarisiz)} hisse için eksik veri yeniden deneniyor: {', '.join(basarisiz)}")
        time.sleep(TEKRAR_BEKLEME)
        for kod in basarisiz:
            if not durum[kod]["kart"]:
                cleaned, kart_ok = cek_kart(session, kod)
                if kart_ok:
                    durum[kod]["kart"] = True
                    if cleaned is not None and not cleaned.empty:
                        all_rows.append(cleaned)
            if not durum[kod]["bolunme"]:
                splits, bol_ok = cek_bolunme(kod, session)
                if bol_ok:
                    durum[kod]["bolunme"] = True
                    if splits:
                        all_extracted_splits.extend(splits)
            time.sleep(TEKRAR_ISTEK_ARASI)

    kart_basarisiz = sorted(k for k, d in durum.items() if not d["kart"])
    bolunme_basarisiz = sorted(k for k, d in durum.items() if not d["bolunme"])
    final_basarisiz = sorted(set(kart_basarisiz) | set(bolunme_basarisiz))

    print("\n===== ÇEKİM ÖZETİ =====")
    print(f"Toplam hisse: {len(tickers)}")
    print(f"Kart sayfası alınamayan ({len(kart_basarisiz)}): {', '.join(kart_basarisiz) if kart_basarisiz else '-'}")
    print(f"Bölünme verisi alınamayan ({len(bolunme_basarisiz)}): {', '.join(bolunme_basarisiz) if bolunme_basarisiz else '-'}")

    # Toptan engelleme kontrolü
    if tickers and len(final_basarisiz) / len(tickers) > MAX_BASARISIZ_ORAN:
        print(f"HATA: Başarısız hisse oranı %{len(final_basarisiz) / len(tickers) * 100:.1f} (> %{MAX_BASARISIZ_ORAN * 100:.0f}). "
              f"Site engelliyor olabilir. Yükleme iptal edildi, Drive'daki eski dosya korunuyor.")
        sys.exit(1)

    # Eski CSV yoksa korunamayacak hisse oranı kontrolü
    if final_basarisiz and old_df is None and len(final_basarisiz) / len(tickers) > MAX_KORUNAMAYAN_ORAN:
        print(f"HATA: {len(final_basarisiz)} hisse alınamadı ve eski CSV'den korunamıyor (oran > %{MAX_KORUNAMAYAN_ORAN * 100:.0f}). Yükleme iptal edildi.")
        sys.exit(1)

    df_verim_final = pd.DataFrame(columns=["Kod", "Yil", "Temettu_Verim_%"])
    df_hb_final = pd.DataFrame(columns=["Kod", "Yil", "Hisse_Basi_TL"])
    df_do_final = pd.DataFrame(columns=["Kod", "Yil", "Dagitma_Orani"])
    
    if all_rows:
        df_scraped = pd.concat(all_rows, ignore_index=True)
        if "Dagitim_Tarihi" in df_scraped.columns:
            df_scraped["Yil"] = df_scraped["Dagitim_Tarihi"].apply(get_mantiki_yil)
            df_scraped["Div_Date"] = df_scraped["Dagitim_Tarihi"].apply(parse_date_to_yyyymmdd)
            df_scraped = df_scraped.dropna(subset=["Yil"])
            
            if "Temettu_Verim_%" in df_scraped.columns:
                df_scraped["Temettu_Verim_%"] = df_scraped["Temettu_Verim_%"].apply(parse_yield)
                df_verim_final = df_scraped[pd.to_numeric(df_scraped['Temettu_Verim_%'], errors='coerce').notnull()].copy()
                df_verim_final["Temettu_Verim_%"] = df_verim_final["Temettu_Verim_%"].astype(float)
                df_verim_final = df_verim_final.groupby(["Kod", "Yil"], as_index=False)["Temettu_Verim_%"].sum()
                
            if "Hisse_Basi_TL" in df_scraped.columns:
                df_scraped["Hisse_Basi_TL"] = df_scraped["Hisse_Basi_TL"].apply(parse_yield)

                # Tarihli temettü olaylarını topla (yıllık toplamdan bağımsız)
                for _, r in df_scraped.iterrows():
                    hb_val = r["Hisse_Basi_TL"]
                    if isinstance(hb_val, (int, float)) and not isinstance(hb_val, bool) and hb_val > 0:
                        all_dated_events.append({
                            "Kod": r["Kod"],
                            "Yil": str(r["Yil"]),
                            "Tarih": format_olay_tarihi(r.get("Div_Date"), r["Yil"]),
                            "Tip": "T",
                            "Deger": float(hb_val)
                        })

                df_hb_temp = df_scraped[pd.to_numeric(df_scraped['Hisse_Basi_TL'], errors='coerce').notnull()].copy()
                if not df_hb_temp.empty:
                    df_hb_temp["Hisse_Basi_TL"] = df_hb_temp["Hisse_Basi_TL"].astype(float)
                    df_hb_final = df_hb_temp.groupby(["Kod", "Yil"], as_index=False)["Hisse_Basi_TL"].sum()
                    
            if "Dagitma_Orani" in df_scraped.columns:
                df_scraped["Dagitma_Orani"] = df_scraped["Dagitma_Orani"].apply(parse_yield)
                df_do_temp = df_scraped[pd.to_numeric(df_scraped['Dagitma_Orani'], errors='coerce').notnull()].copy()
                if not df_do_temp.empty:
                    df_do_temp["Dagitma_Orani"] = df_do_temp["Dagitma_Orani"].astype(float)
                    df_do_final = df_do_temp.groupby(["Kod", "Yil"], as_index=False)["Dagitma_Orani"].sum()

    # Tarihli bedelsiz olaylarını topla (yıllık bileşik orandan bağımsız)
    for sp in all_extracted_splits:
        try:
            b_val = float(sp["Bedelsiz_Oran"])
        except Exception:
            continue
        if b_val > 0:
            all_dated_events.append({
                "Kod": sp["Kod"],
                "Yil": str(sp["Yil"]),
                "Tarih": format_olay_tarihi(sp.get("Split_Date"), sp["Yil"]),
                "Tip": "B",
                "Deger": b_val
            })

    df_splits_final = pd.DataFrame(columns=["Kod", "Yil", "Bedelsiz_Oran"])
    if all_extracted_splits:
        df_temp = pd.DataFrame(all_extracted_splits)
        def calc_compound(series):
            res = 1.0
            for val in series: res *= (1.0 + (float(val) / 100.0))
            return (res - 1.0) * 100.0
            
        df_splits_final = df_temp.groupby(["Kod", "Yil"], as_index=False).agg({"Bedelsiz_Oran": calc_compound})

    raw_api_temettu = fetch_api_data(session, "04")
    if not raw_api_temettu:
        print("HATA: Toplu nakit temettü verisi (API 04) alınamadı. Yükleme iptal edildi, Drive'daki eski dosya korunuyor.")
        sys.exit(1)
    processed_dividends = []
    for satir in raw_api_temettu:
        kod = satir.get("SHHE_HS_KOD") or satir.get("HISSE_KODU") or ""
        tarih = satir.get("SHHE_TARIH") or satir.get("TARIH") or ""
        if not kod or not tarih:
            for k, v in satir.items():
                if not kod and "KOD" in k.upper(): kod = v
                if not tarih and "TARIH" in k.upper(): tarih = v
        nakit_temettu = 0.0
        for k, v in satir.items():
            if ("TEM" in k.upper() and "TUTAR" in k.upper()) or "NAKIT" in k.upper():
                val = parse_turkce_sayi(v)
                if val > nakit_temettu: nakit_temettu = val
        if kod and tarih and nakit_temettu > 0:
            kod = str(kod).strip().upper()
            yil = get_mantiki_yil(tarih)
            if yil: processed_dividends.append({"Kod": kod, "Yil": yil, "Tutar": nakit_temettu})
            
    df_div_final = pd.DataFrame(columns=["Kod", "Yil", "Tutar"])
    if processed_dividends:
        df_div_final = pd.DataFrame(processed_dividends)
        df_div_final = df_div_final.groupby(["Kod", "Yil"], as_index=False)["Tutar"].sum()

    raw_api_arz = fetch_api_data(session, "99")
    processed_ipo = []
    for satir in raw_api_arz:
        kod = satir.get("SHHE_HS_KOD") or satir.get("HISSE_KODU") or ""
        tarih = satir.get("SHHE_TARIH") or satir.get("TARIH") or ""
        if not kod or not tarih:
            for k, v in satir.items():
                if not kod and "KOD" in k.upper(): kod = v
                if not tarih and "TARIH" in k.upper(): tarih = v
        if kod and tarih:
            kod = str(kod).strip().upper()
            yil = get_mantiki_yil(tarih)
            if yil: processed_ipo.append({"Kod": kod, "Arz_Yili": int(yil)})
            
    df_ipo_final = pd.DataFrame(columns=["Kod", "Arz_Yili"])
    if processed_ipo:
        df_ipo_final = pd.DataFrame(processed_ipo)
        df_ipo_final = df_ipo_final.groupby("Kod", as_index=False)["Arz_Yili"].min()
    elif old_df is not None and "Arz_Yili" in old_df.columns:
        # Halka arz listesi alınamadı: ARZ sütunu boşalmasın, eski değerleri koru
        print("UYARI: Halka arz verisi (API 99) alınamadı, ARZ yılları eski CSV'den korunuyor.")
        eski_arz = old_df[old_df["Arz_Yili"].astype(str).str.strip() != ""][["Kod", "Arz_Yili"]].drop_duplicates("Kod").copy()
        eski_arz["Arz_Yili"] = pd.to_numeric(eski_arz["Arz_Yili"], errors="coerce")
        eski_arz = eski_arz.dropna()
        if not eski_arz.empty:
            eski_arz["Arz_Yili"] = eski_arz["Arz_Yili"].astype(int)
            df_ipo_final = eski_arz

    df_base = pd.DataFrame({"Kod": tickers})
    df_base = pd.merge(df_base, df_ipo_final, on="Kod", how="left")
    
    if df_div_final.empty and df_verim_final.empty and df_splits_final.empty:
        df_events = pd.DataFrame(columns=["Kod", "Yil", "Tutar", "Temettu_Verim_%", "Hisse_Basi_TL", "Bedelsiz_Oran", "Dagitma_Orani"])
    else:
        df_events = pd.merge(df_div_final, df_verim_final, on=["Kod", "Yil"], how="outer")
        df_events = pd.merge(df_events, df_hb_final, on=["Kod", "Yil"], how="outer")
        if not df_do_final.empty:
            df_events = pd.merge(df_events, df_do_final, on=["Kod", "Yil"], how="outer")
        else:
            df_events["Dagitma_Orani"] = ""
        df_events = pd.merge(df_events, df_splits_final, on=["Kod", "Yil"], how="outer")

    # Tarihli olaylar sütunu (Olaylar) - mevcut sütunların SONUNA eklenir
    df_olay_final = olaylar_df_olustur(all_dated_events)
    df_events = pd.merge(df_events, df_olay_final, on=["Kod", "Yil"], how="outer")

    toplam_t = sum(1 for e in all_dated_events if e["Tip"] == "T")
    tarihli_t = sum(1 for e in all_dated_events if e["Tip"] == "T" and len(e["Tarih"]) == 10)
    toplam_b = sum(1 for e in all_dated_events if e["Tip"] == "B")
    tarihli_b = sum(1 for e in all_dated_events if e["Tip"] == "B" and len(e["Tarih"]) == 10)
    print(f"Tarihli olay özeti -> Temettü: {tarihli_t}/{toplam_t} tam tarihli | Bedelsiz: {tarihli_b}/{toplam_b} tam tarihli")
        
    df_master = pd.merge(df_base, df_events, on="Kod", how="left")
    
    df_master["Tutar"] = df_master["Tutar"].fillna(0.0)
    df_master["Temettu_Verim_%"] = df_master["Temettu_Verim_%"].fillna("")
    df_master["Hisse_Basi_TL"] = df_master["Hisse_Basi_TL"].fillna("")
    df_master["Dagitma_Orani"] = df_master["Dagitma_Orani"].fillna("")
    df_master["Bedelsiz_Oran"] = df_master["Bedelsiz_Oran"].fillna("")
    df_master["Olaylar"] = df_master["Olaylar"].fillna("")
    df_master["Yil"] = df_master["Yil"].fillna("")
    df_master["Arz_Yili"] = df_master["Arz_Yili"].fillna("")
    df_master = df_master[df_master["Kod"].str.strip() != ""]

    # ===== BAŞARISIZ HİSSELERİN ESKİ VERİSİNİ KORU =====
    if final_basarisiz and old_df is not None:
        old_yil_dolu = old_df["Yil"].astype(str).str.strip() != "" if "Yil" in old_df.columns else pd.Series(False, index=old_df.index)
        eski_verisi_olan = set(old_df.loc[old_yil_dolu, "Kod"])
        korunan = [k for k in final_basarisiz if k in eski_verisi_olan]
        if korunan:
            eski_satirlar = old_df[old_df["Kod"].isin(korunan)].copy()
            for c in df_master.columns:
                if c not in eski_satirlar.columns:
                    eski_satirlar[c] = ""
            eski_satirlar = eski_satirlar[list(df_master.columns)]
            df_master = df_master[~df_master["Kod"].isin(korunan)]
            df_master = pd.concat([df_master, eski_satirlar], ignore_index=True)
            df_master = df_master.sort_values("Kod", kind="stable", ignore_index=True)
            print(f"\nEski veriden KORUNAN hisse sayısı: {len(korunan)} -> {', '.join(korunan)}")
        korunamayan = [k for k in final_basarisiz if k not in korunan]
        if korunamayan:
            print(f"Eski verisi olmadığı için korunamayan (taze/boş haliyle yazılan) hisseler: {', '.join(korunamayan)}")
    elif final_basarisiz:
        print("UYARI: Başarısız hisseler eski CSV bulunamadığı için korunamadı.")

    out_path = "bist_temettu_master.csv"
    df_master.to_csv(out_path, index=False, encoding="utf-8", decimal=".", sep=";")
    upload_to_drive(out_path)

    # Yenilikler penceresi için guncelleme.json üret (Drive yüklemesi başarılı olduktan sonra)
    try:
        guncelleme_yaz(old_df, df_master, tickers, final_basarisiz)
    except Exception as e:
        print(f"UYARI: {GUNCELLEME_DOSYASI} yazılamadı: {e}")

    print("\nGörev başarıyla tamamlandı! Tüm veriler 1990 ve sonrasını kapsayacak şekilde Drive'a yüklendi.")

if __name__ == "__main__":
    main()
