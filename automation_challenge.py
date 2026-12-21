from pathlib import Path
import time

import openpyxl
from playwright.sync_api import sync_playwright

URL = "https://www.theautomationchallenge.com/"
EXCEL_PATH = Path("challenge.xlsx")
PROFILE_DIR = Path(".browser_profile")
SCREENSHOT_PATH = Path("automation_challenge_result.png")

# Mapping: key -> (kolom excel, label di halaman)
FIELDS = {
    "company_name": ("company_name", "Company Name"),
    "address": ("company_address", "Address"),
    "ein": ("employer_identification_number", "EIN"),
    "sector": ("sector", "Sector"),
    "automation_tool": ("automation_tool", "Automation Tool"),
    "annual_saving": ("annual_automation_saving", "Annual Saving"),
    "date": ("date_of_first_project", "Date"),
}

# Cari dan tandai 7 input yang sedang terlihat berdasarkan label terdekatnya
MAP_FIELDS_JS = r"""
(labels) => {
    document.querySelectorAll('[data-field]').forEach(el => el.removeAttribute('data-field'));

    const visible = (el) => {
        if (!el) return false;
        const s = getComputedStyle(el);
        const r = el.getBoundingClientRect();
        return s.display !== 'none' && s.visibility !== 'hidden' && r.width >= 15 && r.height >= 15;
    };
    const norm = (t) => (t || '').replace(/\s+/g, ' ').trim().replace(/:$/, '').toLowerCase();
    const skipAuth = (inp) => {
        const t = (inp.type || '').toLowerCase();
        const ph = (inp.placeholder || '').toLowerCase();
        return ['password', 'email', 'hidden', 'checkbox', 'radio'].includes(t)
            || ['first name', 'last name', 'email', 'password'].includes(ph);
    };

    const inputs = [...document.querySelectorAll('input')].filter(i => visible(i) && !skipAuth(i));
    const labelToKey = Object.fromEntries(Object.entries(labels).map(([k, v]) => [norm(v), k]));
    const matched = {};
    const used = new Set();

    // 1. Cek parent container terdekat yang berisi 1 input + 1 label
    for (const inp of inputs) {
        let cur = inp.parentElement;
        for (let i = 0; i < 5 && cur; i++, cur = cur.parentElement) {
            const inside = [...cur.querySelectorAll('input')].filter(x => visible(x) && !skipAuth(x));
            if (inside.length !== 1) break;
            const lines = (cur.innerText || '').split(/\r?\n/).map(norm).filter(Boolean);
            const key = lines.map(l => labelToKey[l]).find(Boolean);
            if (key && !matched[key]) {
                matched[key] = inp;
                used.add(inp);
                break;
            }
        }
    }

    // 2. Fallback jarak tepi terdekat antara label dan input
    const remInputs = inputs.filter(i => !used.has(i));
    if (remInputs.length > 0 && Object.keys(matched).length < Object.keys(labels).length) {
        const labelNodes = [...document.querySelectorAll('div, span, label, p')]
            .filter(el => el.children.length === 0 && visible(el))
            .map(el => ({ key: labelToKey[norm(el.innerText)], rect: el.getBoundingClientRect() }))
            .filter(x => x.key && !matched[x.key]);

        const pairs = [];
        for (const lbl of labelNodes) {
            for (const inp of remInputs) {
                const r = inp.getBoundingClientRect();
                const dx = Math.max(0, lbl.rect.left - r.right, r.left - lbl.rect.right);
                const dy = Math.max(0, lbl.rect.top - r.bottom, r.top - lbl.rect.bottom);
                pairs.push({ key: lbl.key, inp, dist: Math.hypot(dx, dy) });
            }
        }
        pairs.sort((a, b) => a.dist - b.dist);
        for (const p of pairs) {
            if (!matched[p.key] && !used.has(p.inp)) {
                matched[p.key] = p.inp;
                used.add(p.inp);
            }
        }
    }

    for (const [key, inp] of Object.entries(matched)) {
        inp.setAttribute('data-field', key);
    }
    return Object.keys(matched).length;
}
"""

CHECK_POPUP_JS = r"""
() => {
    const visible = (el) => {
        const s = getComputedStyle(el);
        const r = el.getBoundingClientRect();
        return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 20 && r.height > 20;
    };
    const hasCaptchaFrame = [...document.querySelectorAll('iframe')].some(
        f => /captcha/i.test((f.src || '') + (f.title || '')) && visible(f)
    );
    if (hasCaptchaFrame) return 'captcha';

    for (const pop of document.querySelectorAll('.bubble-element.Popup, [role="dialog"]')) {
        if (!visible(pop)) continue;
        const txt = (pop.innerText || '').toLowerCase();
        if (/captcha|not a robot|verify/.test(txt)) return 'captcha';
        if (/congratulations|accuracy|success rate|try again/.test(txt)) return 'done';
    }
    return 'none';
}
"""


def load_excel(path: Path) -> list[dict[str, str]]:
    wb = openpyxl.load_workbook(path, data_only=True)
    rows = list(wb.active.iter_rows(values_only=True))
    headers = [str(h).strip() for h in rows[0]]
    idx = {name: i for i, name in enumerate(headers)}

    data = []
    for row in rows[1:]:
        if all(c is None or str(c).strip() == "" for c in row):
            continue
        data.append({
            key: "" if row[idx[col]] is None else str(row[idx[col]]).strip()
            for key, (col, _) in FIELDS.items()
        })
    return data


def wait_captcha_if_shown(page) -> str:
    state = page.evaluate(CHECK_POPUP_JS)
    if state == "captcha":
        print("Popup reCAPTCHA muncul, selesaikan manual di browser...")
        while page.evaluate(CHECK_POPUP_JS) == "captcha":
            page.wait_for_timeout(300)
        page.wait_for_timeout(150)
        state = page.evaluate(CHECK_POPUP_JS)
    return state


def main():
    SCREENSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
    EXCEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    labels = {k: lbl for k, (_, lbl) in FIELDS.items()}

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR.resolve()),
            headless=False,
            viewport={"width": 1366, "height": 860},
            accept_downloads=True,
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(URL, wait_until="domcontentloaded", timeout=30000)
        page.get_by_role("button", name="Start").wait_for(state="visible", timeout=20000)

        # Download Excel otomatis jika belum ada
        if not EXCEL_PATH.exists():
            with page.expect_download(timeout=20000) as dl:
                page.get_by_text("Download Excel Spreadsheet").click()
            dl.value.save_as(str(EXCEL_PATH))

        records = load_excel(EXCEL_PATH)
        print(f"Loaded {len(records)} rows from {EXCEL_PATH}")

        # Tunggu login manual jika belum login (cukup sekali, sesi tersimpan)
        login_btn = page.get_by_role("button", name="SIGN UP OR LOGIN")
        if login_btn.count() > 0 and login_btn.first.is_visible():
            print("Silakan login dulu di browser...")
            while login_btn.count() > 0 and login_btn.first.is_visible():
                page.wait_for_timeout(500)
            page.wait_for_timeout(800)

        t0 = time.perf_counter()
        page.get_by_role("button", name="Start").click()
        page.get_by_role("button", name="Submit").wait_for(state="visible", timeout=15000)

        for i, row in enumerate(records, start=1):
            if wait_captcha_if_shown(page) == "done":
                break

            # Tunggu sampai 7 field terdeteksi
            count = 0
            for _ in range(100):
                if wait_captcha_if_shown(page) == "done":
                    break
                count = page.evaluate(MAP_FIELDS_JS, labels)
                if count == 7:
                    break
                page.wait_for_timeout(50)

            if count < 7:
                raise RuntimeError(f"Row {i}: hanya menemukan {count}/7 field")

            # Isi 7 field + blur + cek ulang sebelum Submit
            for key, val in row.items():
                page.locator(f'[data-field="{key}"]').fill(val, timeout=5000)
            page.evaluate("() => document.activeElement && document.activeElement.blur()")

            # Isi ulang jika ada field yang ter-reset redraw
            for key, val in row.items():
                loc = page.locator(f'[data-field="{key}"]')
                if loc.input_value() != val:
                    loc.fill(val, timeout=5000)
            page.evaluate("() => document.activeElement && document.activeElement.blur()")

            page.get_by_role("button", name="Submit").first.click(timeout=5000)

            if i % 10 == 0:
                print(f"Progress: {i}/{len(records)} ({time.perf_counter() - t0:.2f}s)")

            # Tunggu semua 7 input kosong/berpindah sebelum lanjut baris berikutnya
            if i < len(records):
                try:
                    page.wait_for_function(
                        """() => {
                            const hasPopup = [...document.querySelectorAll('.bubble-element.Popup, [role="dialog"], iframe[src*="captcha"]')]
                                .some(el => getComputedStyle(el).display !== 'none' && el.getBoundingClientRect().width > 20);
                            if (hasPopup) return true;
                            const els = [...document.querySelectorAll('[data-field]')];
                            return els.length < 7 || els.every(el => !el.isConnected || el.value === '');
                        }""",
                        timeout=4000,
                    )
                except Exception:
                    pass

        page.wait_for_timeout(1500)
        page.screenshot(path=str(SCREENSHOT_PATH))
        print(f"Selesai dalam {time.perf_counter() - t0:.2f}s | Screenshot: {SCREENSHOT_PATH}")
        input("Tekan Enter untuk menutup browser...")
        context.close()


if __name__ == "__main__":
    main()
