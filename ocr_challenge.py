import asyncio
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from io import BytesIO
from pathlib import Path
import re
import sys

import httpx
import numpy as np
from PIL import Image
from playwright.async_api import async_playwright
from rapidocr_onnxruntime import RapidOCR

BASE_URL = "https://rpachallengeocr.azurewebsites.net"
CSV_PATH = Path("ocr_result.csv")
SCREENSHOT_PATH = Path("ocr_challenge_result.png")

# Area crop (x1, y1, x2, y2) sesuai 2 template invoice resmi
BOXES_T1 = {
    "company": (56, 174, 230, 204),
    "inv_no": (680, 76, 780, 108),
    "date": (660, 146, 775, 177),
    "total": (660, 179, 775, 211),
}
BOXES_T2 = {
    "company": (50, 56, 260, 94),
    "date": (645, 98, 750, 128),
    "inv_no": (610, 120, 750, 148),
    "total": (625, 663, 735, 692),
}

MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def crop_tight(img: Image.Image, box: tuple[int, int, int, int], pad: int = 6) -> np.ndarray:
    crop = img.crop(box)
    gray = np.array(crop.convert("L"))
    ys, xs = np.where(gray < 180)
    if len(xs) == 0:
        return np.array(crop)
    x0, x1 = max(0, int(xs.min()) - pad), min(gray.shape[1], int(xs.max()) + pad + 1)
    y0, y1 = max(0, int(ys.min()) - pad), min(gray.shape[0], int(ys.max()) + pad + 1)
    return np.array(crop.crop((x0, y0, x1, y1)))


def format_date(text: str) -> str:
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    m = re.search(r"([A-Za-z]{3})[a-z]*\s*(\d{1,2})\s*[,.]\s*(\d{4})", text)
    if m:
        mon = MONTHS[m.group(1).lower()]
        return f"{int(m.group(2)):02d}-{mon:02d}-{m.group(3)}"
    raise ValueError(f"Format tanggal tidak dikenal: {text}")


def extract_invoice(img_bytes: bytes, ocr: RapidOCR) -> dict[str, str]:
    img = Image.open(BytesIO(img_bytes)).convert("RGB")
    boxes = BOXES_T1 if img.size == (816, 1056) else BOXES_T2

    raw = {}
    for key, box in boxes.items():
        res, _ = ocr(crop_tight(img, box))
        raw[key] = res[0][0].strip() if res else ""

    inv_no = re.search(r"(\d{4,})", raw["inv_no"]).group(1)
    inv_date = format_date(raw["date"])
    company = re.sub(r"\s+", " ", raw["company"]).strip()
    total = f"{float(re.search(r'(\d+\.\d{2})', raw['total'].replace(',', '')).group(1)):.2f}"

    return {
        "InvoiceNo": inv_no,
        "InvoiceDate": inv_date,
        "CompanyName": company,
        "TotalDue": total,
    }


async def run(headless: bool = False):
    CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    SCREENSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)

    # Pre-warm model OCR sebelum klik START
    ocr = RapidOCR(use_det=False, use_cls=False)
    ocr(np.zeros((32, 128, 3), dtype=np.uint8))

    async with httpx.AsyncClient(base_url=BASE_URL, timeout=15.0) as client:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=headless)
            page = await browser.new_page(viewport={"width": 1366, "height": 860})

            await page.goto(BASE_URL, wait_until="networkidle")
            await page.wait_for_selector("#tableSandbox tbody tr")
            await client.head("/invoices/example.csv")  # pre-warm koneksi

            async with page.expect_response(lambda r: "/seed" in r.url and r.status == 200) as resp_info:
                await page.click("#start")
            resp = await resp_info.value

            srv_date = resp.headers.get("date")
            today = parsedate_to_datetime(srv_date).date() if srv_date else date.today()
            await page.wait_for_function("() => document.querySelector('#hash').value.length > 0")

            # Baca semua baris tabel lintas halaman
            rows = []
            while True:
                page_rows = await page.eval_on_selector_all(
                    "#tableSandbox tbody tr",
                    """trs => trs.map(tr => {
                        const tds = tr.querySelectorAll('td');
                        return {
                            id: tds[1].innerText.trim(),
                            duedate: tds[2].innerText.trim(),
                            invoice: tds[3].querySelector('a').getAttribute('href')
                        };
                    })""",
                )
                rows.extend(page_rows)
                next_btn = page.locator("#tableSandbox_next")
                if "disabled" in (await next_btn.get_attribute("class") or ""):
                    break
                await next_btn.click()

            # Filter hanya Due Date <= hari ini
            due_rows = [
                r for r in rows
                if datetime.strptime(r["duedate"], "%d-%m-%Y").date() <= today
            ]

            # Download gambar secara paralel lalu jalankan OCR
            async def download(url: str) -> bytes:
                r = await client.get(url)
                r.raise_for_status()
                return r.content

            images = await asyncio.gather(*(download(r["invoice"]) for r in due_rows))
            loop = asyncio.get_running_loop()
            with ThreadPoolExecutor(max_workers=2) as pool:
                parsed = await asyncio.gather(
                    *(loop.run_in_executor(pool, extract_invoice, img, ocr) for img in images)
                )

            with CSV_PATH.open("w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f, lineterminator="\r\n")
                writer.writerow(["ID", "DueDate", "InvoiceNo", "InvoiceDate", "CompanyName", "TotalDue"])
                for row, inv in zip(due_rows, parsed):
                    writer.writerow([
                        row["id"], row["duedate"],
                        inv["InvoiceNo"], inv["InvoiceDate"], inv["CompanyName"], inv["TotalDue"],
                    ])

            await page.locator("#submit input[type='file']").set_input_files(str(CSV_PATH.resolve()))
            await page.wait_for_selector(".success-container", state="visible", timeout=15000)

            badge = (await page.locator(".success-badge").inner_text()).strip()
            score = (await page.locator(".success-score").inner_text()).strip()
            await page.evaluate("window.scrollTo(0, 0)")
            await page.wait_for_timeout(150)
            await page.screenshot(path=str(SCREENSHOT_PATH))

            print(f"{badge} - {score}")
            print(f"CSV: {CSV_PATH} | Screenshot: {SCREENSHOT_PATH}")

            if not headless:
                input("Tekan Enter untuk menutup browser...")
            await browser.close()


if __name__ == "__main__":
    asyncio.run(run(headless="--headless" in sys.argv))
