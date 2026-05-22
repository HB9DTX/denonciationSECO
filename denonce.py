"""
denonciationSECO/denonce.py

1. Logs into the local internet box at https://192.168.1.1 (Sagemcom-family GUI),
   reads the recent call log (headless).
2. Shows the calls in a Tkinter dialog so the user can pick one.
3. Opens the SECO unfair-competition complaint form in a visible browser with
   personal info and the selected call info prefilled, ready for review + submit.

Setup:
    pip install playwright
    python -m playwright install chromium
    copy config.example.json config.json      # then edit config.json
    python denonce.py
"""

import asyncio
import json
import re
import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Optional

from playwright.async_api import TimeoutError as PWTimeout
from playwright.async_api import async_playwright

CONFIG_PATH = Path(__file__).parent / "config.json"
BOX_URL = "https://192.168.1.1"
CALL_LOG_URL = f"{BOX_URL}/0.8/gui/#/phonebook/callLog"
SECO_URL = (
    "https://www.seco.admin.ch/seco/fr/home/Werbe_Geschaeftsmethoden/"
    "Unlauterer_Wettbewerb/Beschwerde_melden/beschwerde_werbeanruf.html"
)


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        sys.exit(
            f"Missing {CONFIG_PATH}.\n"
            "Copy config.example.json to config.json and fill in your data."
        )
    with CONFIG_PATH.open(encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# Box: login + scrape call log
# ---------------------------------------------------------------------------

DATE_RE = re.compile(r"\d{1,2}[./]\d{1,2}[./]\d{2,4}")
TIME_RE = re.compile(r"^\d{1,2}[h:]\d{2}$")
DUR_RE = re.compile(r"\d+m\d+s|^\d{1,2}:\d{2}$")
PHONE_RE = re.compile(r"^[+0]\d[\d ]{6,}$")


async def fetch_call_log(box_password: str, headed: bool = False) -> list[dict]:
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=not headed)
        context = await browser.new_context(ignore_https_errors=True)
        page = await context.new_page()

        await page.goto(BOX_URL, wait_until="domcontentloaded")
        await page.wait_for_load_state("networkidle")
        await page.wait_for_timeout(1500)

        pwd = page.locator("input[type='password']:visible").first
        await pwd.wait_for(state="visible", timeout=20000)
        await pwd.fill(box_password)

        submit = page.locator(
            "button[type='submit']:visible, input[type='submit']:visible, "
            "button:visible:has-text('Connecter'), "
            "button:visible:has-text('Connexion'), "
            "button:visible:has-text('Se connecter'), "
            "button:visible:has-text('Login'), "
            "button:visible:has-text('OK')"
        ).first
        try:
            await submit.click(timeout=3000)
        except PWTimeout:
            await pwd.press("Enter")

        await page.wait_for_load_state("networkidle")

        # Wait until we're past the login (password field gone / hidden).
        try:
            await page.wait_for_function(
                "() => !document.querySelector('input[type=password]:not(.ng-hide)')",
                timeout=15000,
            )
        except PWTimeout:
            pass

        await page.goto(CALL_LOG_URL, wait_until="domcontentloaded")
        await page.wait_for_load_state("networkidle")
        await page.wait_for_timeout(1500)

        # Belt-and-braces: explicitly click the "Journal d'appel" tab in case the
        # SPA landed on the Contacts tab instead.
        for clicker in (
            lambda: page.get_by_role("tab", name=re.compile("Journal", re.I)).first.click(timeout=3000),
            lambda: page.locator("a:has-text(\"Journal d'appel\"), button:has-text(\"Journal d'appel\")").first.click(timeout=3000),
            lambda: page.get_by_text("Journal d'appel", exact=False).first.click(timeout=3000),
        ):
            try:
                await clicker()
                break
            except Exception:
                continue

        await page.wait_for_timeout(1000)

        # Wait for an actual phone number to land inside a <td>.
        try:
            await page.wait_for_function(
                r"""() => Array.from(document.querySelectorAll('table td'))
                    .some(td => /\b0\d{9}\b/.test(td.innerText.replace(/\s+/g,'')))""",
                timeout=15000,
            )
        except PWTimeout:
            pass

        rows = await page.evaluate(
            r"""() => {
                // Strategy 1: real <table> with <td> cells.
                const tables = Array.from(document.querySelectorAll('table'));
                for (const t of tables) {
                    const trs = Array.from(t.querySelectorAll('tbody tr, tr')).filter(
                        tr => tr.querySelectorAll('td').length >= 3
                    );
                    if (trs.length > 0) {
                        return trs.map(tr =>
                            Array.from(tr.querySelectorAll('td')).map(td => td.innerText.trim())
                        );
                    }
                }
                // Strategy 2: ARIA grid / role=row.
                const aria = Array.from(document.querySelectorAll('[role="row"]'));
                if (aria.length > 0) {
                    const out = aria.map(r =>
                        Array.from(r.querySelectorAll('[role="cell"], [role="gridcell"], td'))
                            .map(c => c.innerText.trim())
                    ).filter(r => r.length >= 3);
                    if (out.length > 0) return out;
                }
                // Strategy 3: any DOM node whose text contains a phone-number-looking
                // string AND a date-looking string AND has at least 3 children.
                const phone = /\b0\d[\d ]{6,}\b/;
                const date  = /\b\d{1,2}[./]\d{1,2}[./]\d{2,4}\b/;
                const all = Array.from(document.querySelectorAll('*'));
                const candidates = all.filter(el => {
                    if (el.children.length < 3 || el.children.length > 20) return false;
                    const t = el.innerText || '';
                    return phone.test(t) && date.test(t);
                });
                // Pick the candidate with the most "row-like" siblings.
                const groups = new Map();
                for (const el of candidates) {
                    const parent = el.parentElement;
                    if (!parent) continue;
                    const key = parent;
                    groups.set(key, (groups.get(key) || []).concat([el]));
                }
                let best = [];
                for (const [, siblings] of groups) {
                    if (siblings.length > best.length) best = siblings;
                }
                if (best.length > 0) {
                    return best.map(row =>
                        Array.from(row.children).map(c => (c.innerText || '').trim())
                    );
                }
                return [];
            }"""
        )

        # Debug: if nothing found, save the page HTML and a screenshot so we can
        # adjust the selectors.
        if not rows:
            debug_dir = Path(__file__).parent / "debug"
            debug_dir.mkdir(exist_ok=True)
            html = await page.content()
            (debug_dir / "calllog.html").write_text(html, encoding="utf-8")
            await page.screenshot(
                path=str(debug_dir / "calllog.png"), full_page=True
            )
            print(
                f"⚠️  Journal vide après scraping. HTML + capture sauvegardés dans "
                f"{debug_dir}"
            )

        await browser.close()

    parsed: list[dict] = []
    for cols in rows:
        entry = {
            "date": "",
            "time": "",
            "duration": "",
            "spam_number": "",
            "own_number": "",
            "raw": " | ".join(cols),
        }
        phones: list[str] = []
        for c in cols:
            stripped = c.strip()
            compact = stripped.replace(" ", "")
            if DATE_RE.search(stripped):
                entry["date"] = DATE_RE.search(stripped).group(0)
            elif TIME_RE.match(stripped) and not entry["time"]:
                entry["time"] = stripped
            elif DUR_RE.search(stripped) and not entry["duration"]:
                entry["duration"] = stripped
            elif PHONE_RE.match(compact):
                phones.append(stripped)
        if phones:
            entry["spam_number"] = phones[0]
            if len(phones) > 1:
                entry["own_number"] = phones[-1]
        parsed.append(entry)

    return parsed


# ---------------------------------------------------------------------------
# Tkinter call picker
# ---------------------------------------------------------------------------


def pick_call_gui(calls: list[dict]) -> Optional[dict]:
    if not calls:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("Aucun appel", "Aucun appel trouvé dans le journal.")
        root.destroy()
        return None

    selection: dict = {"value": None}

    root = tk.Tk()
    root.title("Sélectionnez l'appel à dénoncer")
    root.geometry("900x400")

    frame = ttk.Frame(root, padding=10)
    frame.pack(fill=tk.BOTH, expand=True)

    cols = ("date", "time", "duration", "spam_number", "own_number")
    headers = {
        "date": "Date",
        "time": "Heure",
        "duration": "Durée",
        "spam_number": "Appelant (à dénoncer)",
        "own_number": "Votre numéro",
    }
    tree = ttk.Treeview(frame, columns=cols, show="headings")
    for col in cols:
        tree.heading(col, text=headers[col])
        tree.column(col, width=160, anchor=tk.W)
    for idx, c in enumerate(calls):
        tree.insert(
            "",
            tk.END,
            iid=str(idx),
            values=(c["date"], c["time"], c["duration"], c["spam_number"], c["own_number"]),
        )
    tree.pack(fill=tk.BOTH, expand=True)
    if calls:
        tree.selection_set("0")
        tree.focus("0")

    def on_ok() -> None:
        sel = tree.selection()
        if not sel:
            messagebox.showwarning("Sélection", "Veuillez choisir un appel.")
            return
        selection["value"] = calls[int(sel[0])]
        root.destroy()

    def on_cancel() -> None:
        root.destroy()

    btns = ttk.Frame(root, padding=10)
    btns.pack(fill=tk.X)
    ttk.Button(btns, text="Annuler", command=on_cancel).pack(side=tk.RIGHT)
    ttk.Button(btns, text="OK", command=on_ok).pack(side=tk.RIGHT, padx=5)
    tree.bind("<Double-1>", lambda _e: on_ok())

    root.mainloop()
    return selection["value"]


# ---------------------------------------------------------------------------
# SECO: open visible browser with form prefilled
# ---------------------------------------------------------------------------


async def open_prefilled_seco(cfg: dict, call: dict) -> None:
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)
        context = await browser.new_context(ignore_https_errors=True)
        page = await context.new_page()
        await page.goto(SECO_URL, wait_until="domcontentloaded")
        await page.wait_for_load_state("networkidle")

        async def fill_by_label(label_substring: str, value: str) -> None:
            if not value:
                return
            pattern = re.compile(re.escape(label_substring), re.I)
            # Try role=textbox first (filters to actual form inputs, ignores menu
            # links whose aria-label may incidentally contain the same word, e.g.
            # "Inspections cantonales du travail" matching "Canton").
            for factory in (
                lambda: page.get_by_role("textbox", name=pattern),
                lambda: page.get_by_label(pattern),
            ):
                try:
                    await factory().first.fill(value, timeout=3000)
                    print(f"  ✓ {label_substring}: {value}")
                    return
                except Exception:
                    continue
            print(f"  ⚠️  Could not fill '{label_substring}'")

        async def check_radio(question_substring: str, option_label: str) -> None:
            """Click the radio labelled `option_label` inside the row containing
            `question_substring`. Done in JS to handle:
              - curly vs straight apostrophes
              - long labels split across text nodes
              - the <label> overlapping the <input> visually."""
            try:
                result = await page.evaluate(
                    r"""(args) => {
                        const [qSub, optSub] = args;
                        const norm = s => (s || '')
                            .replace(/[’‘ʼ]/g, "'")
                            .replace(/\s+/g, ' ')
                            .toLowerCase()
                            .trim();
                        const qN = norm(qSub);
                        const optN = norm(optSub);
                        // Find smallest element whose own text contains the question.
                        const all = Array.from(document.querySelectorAll('*'));
                        const matching = all.filter(
                            el => norm(el.innerText).includes(qN)
                        );
                        if (matching.length === 0) return {error: 'question not found'};
                        matching.sort(
                            (a, b) => (a.innerText || '').length - (b.innerText || '').length
                        );
                        let scope = matching[0];
                        for (let i = 0; i < 12 && scope; i++) {
                            const radios = scope.querySelectorAll('input[type=radio]');
                            for (const r of radios) {
                                let lbl = '';
                                if (r.id) {
                                    const lblEl = document.querySelector(
                                        'label[for="' + CSS.escape(r.id) + '"]'
                                    );
                                    if (lblEl) lbl = lblEl.innerText;
                                }
                                if (!lbl) {
                                    const parent = r.closest('label');
                                    if (parent) lbl = parent.innerText;
                                }
                                if (norm(lbl).includes(optN)) {
                                    r.checked = true;
                                    r.click();
                                    r.dispatchEvent(new Event('change', {bubbles: true}));
                                    return {ok: true};
                                }
                            }
                            scope = scope.parentElement;
                        }
                        return {error: 'matching radio not found near question'};
                    }""",
                    [question_substring, option_label],
                )
                if result.get("ok"):
                    print(f"  ✓ {question_substring} → {option_label}")
                else:
                    print(
                        f"  ⚠️  {question_substring} → {option_label}: {result.get('error')}"
                    )
            except Exception as exc:
                print(
                    f"  ⚠️  Could not check '{question_substring}' = '{option_label}': {exc}"
                )

        async def check_radio_by_label(option_substring: str) -> None:
            """Click a single radio identified by its own label text (no question scoping)."""
            try:
                radio = page.get_by_label(
                    re.compile(re.escape(option_substring), re.I)
                ).first
                await radio.check(timeout=5000, force=True)
                print(f"  ✓ radio: {option_substring}")
            except Exception as exc:
                print(f"  ⚠️  Could not check radio '{option_substring}': {exc}")

        async def solve_captcha() -> None:
            try:
                info = await page.evaluate(
                    r"""() => {
                        // Find a text node that contains the captcha helper text.
                        const tw = document.createTreeWalker(
                            document.body, NodeFilter.SHOW_TEXT
                        );
                        let helper = null;
                        let n;
                        while ((n = tw.nextNode())) {
                            if (/captcha|solution du calcul/i.test(n.nodeValue || '')) {
                                helper = n.parentElement;
                                break;
                            }
                        }
                        if (!helper) return {error: 'helper text not found'};
                        // Walk up looking for the math expression and the nearest input.
                        let scope = helper;
                        let math = null;
                        let input = null;
                        for (let i = 0; i < 8 && scope; i++) {
                            if (!math) {
                                const m = (scope.innerText || '').match(
                                    /(\d+)\s*([+\-*x×÷/])\s*(\d+)/
                                );
                                if (m) math = m;
                            }
                            if (!input && scope.querySelectorAll) {
                                const cands = scope.querySelectorAll(
                                    'input[type=text], input[type=number], input:not([type])'
                                );
                                for (const c of cands) {
                                    if (c.offsetParent === null) continue;
                                    input = c;
                                    break;
                                }
                            }
                            if (math && input) break;
                            scope = scope.parentElement;
                        }
                        if (!math) return {error: 'math expression not found'};
                        if (!input) return {error: 'captcha input not found'};
                        return {
                            a: math[1], op: math[2], b: math[3],
                            id: input.id || '', name: input.name || ''
                        };
                    }"""
                )
                if "error" in info:
                    print(f"  ⚠️  Captcha: {info['error']}")
                    return
                a, b = int(info["a"]), int(info["b"])
                op = info["op"]
                if op == "+":
                    value = a + b
                elif op == "-":
                    value = a - b
                elif op in ("*", "x", "×"):
                    value = a * b
                elif op in ("/", "÷"):
                    value = a // b
                else:
                    print(f"  ⚠️  Captcha: opérateur inconnu '{op}'")
                    return
                if info["id"]:
                    sel = f"#{info['id']}"
                elif info["name"]:
                    sel = f"input[name='{info['name']}']"
                else:
                    print("  ⚠️  Captcha: input sans id/name")
                    return
                await page.locator(sel).first.fill(str(value), timeout=5000)
                print(f"  ✓ Captcha: {a} {op} {b} = {value}")
            except Exception as exc:
                print(f"  ⚠️  Captcha: {exc}")

        date_time = f"{call.get('date', '')} {call.get('time', '')}".strip()
        own_number = call.get("own_number") or cfg.get("own_number", "")

        print("Pré-remplissage du formulaire SECO…")
        await fill_by_label("Nom / Prénom", cfg.get("name", ""))
        await fill_by_label("Rue / No", cfg.get("street", ""))
        await fill_by_label("NPA / Localité", cfg.get("npa_city", ""))
        await fill_by_label("Canton", cfg.get("canton", ""))
        await fill_by_label("E-mail", cfg.get("email", ""))
        await fill_by_label(
            "opérateur de télécommunication", cfg.get("telecom_operator", "")
        )
        await fill_by_label("ciblé par le démarchage", own_number)
        await fill_by_label("appel entrant", call.get("spam_number", ""))
        await fill_by_label("Date et heure", date_time)

        # Radios
        await check_radio_by_label("n'était pas inscrit dans l'annuaire")
        await check_radio("J'ai répondu à l'appel", "Oui")
        await check_radio("J'autorise le SECO", "Oui")

        # Captcha
        await solve_captcha()

        print(
            "\n✅ Formulaire pré-rempli dans le navigateur.\n"
            "   Vérifiez, complétez les champs manquants, puis soumettez vous-même.\n"
            "   Appuyez sur ENTRÉE ici pour fermer le navigateur."
        )
        await asyncio.get_event_loop().run_in_executor(None, input)
        await browser.close()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


async def main() -> None:
    cfg = load_config()

    print("→ Connexion à la box et récupération du journal d'appels (headless)…")
    try:
        calls = await fetch_call_log(cfg["box_password"], headed=False)
    except Exception as exc:
        print(f"⚠️  Échec en mode headless ({exc}). Nouvelle tentative en mode visible…")
        calls = await fetch_call_log(cfg["box_password"], headed=True)

    print(f"→ {len(calls)} appel(s) récupéré(s).")
    chosen = pick_call_gui(calls)
    if not chosen:
        print("Annulé.")
        return

    print(
        f"→ Appel sélectionné: {chosen.get('spam_number')} "
        f"le {chosen.get('date')} {chosen.get('time')}"
    )
    await open_prefilled_seco(cfg, chosen)


if __name__ == "__main__":
    asyncio.run(main())
