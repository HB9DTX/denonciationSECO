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
# Nouveau formulaire eForm du SECO (l'ancienne URL seco.admin.ch n'est plus
# utilisable pour les dénonciations d'appels publicitaires).
SECO_URL = "https://www.eform.admin.ch/#wbf-seco-beschwerdeformular"


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        sys.exit(
            f"Missing {CONFIG_PATH}.\n"
            "Copy config.example.json to config.json and fill in your data."
        )
    with CONFIG_PATH.open(encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# Données personnelles : le nouveau formulaire eForm sépare les champs
# (Prénom/Nom, Rue/Numéro, NPA/Localité). On lit les nouvelles clés si
# présentes, sinon on dérive depuis les anciennes clés combinées pour rester
# compatible avec les config.json existants.
# ---------------------------------------------------------------------------


def derive_personal(cfg: dict) -> dict:
    p: dict = {
        "first_name": cfg.get("first_name", ""),
        "last_name": cfg.get("last_name", ""),
        "street": cfg.get("street_name", ""),
        "street_number": cfg.get("street_number", ""),
        "npa": cfg.get("npa", ""),
        "city": cfg.get("city", ""),
        "canton": cfg.get("canton", ""),
        "country": cfg.get("country", "Suisse"),
        "email": cfg.get("email", ""),
        "phone": cfg.get("phone", ""),
    }

    # Prénom / Nom depuis l'ancienne clé combinée "name" (format "Nom Prénom").
    if not (p["first_name"] and p["last_name"]) and cfg.get("name"):
        parts = cfg["name"].split()
        if len(parts) >= 2:
            p["last_name"] = p["last_name"] or parts[0]
            p["first_name"] = p["first_name"] or " ".join(parts[1:])
        else:
            p["last_name"] = p["last_name"] or cfg["name"]

    # Rue / Numéro depuis l'ancienne clé combinée "street" (ex. "Ribaudes 11").
    if not (p["street"] and p["street_number"]) and cfg.get("street"):
        m = re.match(r"^(.*?)[\s,]+(\d+\s*\w*)$", cfg["street"].strip())
        if m:
            p["street"] = p["street"] or m.group(1).strip()
            p["street_number"] = p["street_number"] or m.group(2).strip()
        else:
            p["street"] = p["street"] or cfg["street"]

    # NPA / Localité depuis l'ancienne clé combinée "npa_city" (ex. "2000 Neuchâtel").
    if not (p["npa"] and p["city"]) and cfg.get("npa_city"):
        m = re.match(r"^\s*(\d{4})\s+(.*)$", cfg["npa_city"].strip())
        if m:
            p["npa"] = p["npa"] or m.group(1)
            p["city"] = p["city"] or m.group(2).strip()
        else:
            p["city"] = p["city"] or cfg["npa_city"]

    return p


def normalize_ch_number(num: str) -> str:
    digits = re.sub(r"[^\d+]", "", num or "")
    digits = re.sub(r"^\+41", "0", digits)
    digits = re.sub(r"^0041", "0", digits)
    return re.sub(r"\D", "", digits)


def format_swiss_number(num: str) -> str:
    """Met un numéro suisse au format attendu par le formulaire (0xx xxx xx xx)."""
    d = normalize_ch_number(num)
    if len(d) == 10 and d.startswith("0"):
        return f"{d[0:3]} {d[3:6]} {d[6:8]} {d[8:10]}"
    return (num or "").strip()


def classify_number_type(num: str) -> Optional[str]:
    """Devine l'option « Type de numéro de téléphone » à partir du numéro.

    Renvoie le préfixe du libellé de l'option dans le formulaire :
    'Numéro mobile', 'Numéro fixe' ou 'Numéros 080' (numéros de service)."""
    d = normalize_ch_number(num)
    if not d.startswith("0") or len(d) < 3:
        return None
    prefix2 = d[1:3]
    if prefix2 in {"74", "75", "76", "77", "78", "79"}:
        return "Numéro mobile"
    if prefix2 in {"80", "84", "90"}:
        return "Numéros 080"
    return "Numéro fixe"


def parse_call_datetime(date_str: str, time_str: str) -> Optional[str]:
    """Convertit date + heure du journal en valeur datetime-local (YYYY-MM-DDTHH:MM)."""
    from datetime import datetime

    m = re.search(r"(\d{1,2})[./](\d{1,2})[./](\d{2,4})", date_str or "")
    if not m:
        return None
    d, mo, y = m.groups()
    year = int(y)
    if year < 100:
        year += 2000
    hh, mm = 0, 0
    tm = re.search(r"(\d{1,2})[h:](\d{2})", time_str or "")
    if tm:
        hh, mm = int(tm.group(1)), int(tm.group(2))
    try:
        dt = datetime(year, int(mo), int(d), hh, mm)
    except ValueError:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M")


# ---------------------------------------------------------------------------
# Box: login + scrape call log
# ---------------------------------------------------------------------------

# Un libellé « Contactez » contenant une lettre est un contact enregistré
# (un proche), à ne PAS dénoncer au SECO.
LETTER_RE = re.compile(r"[A-Za-zÀ-ÿ]")
DIRECTION_FR = {
    "incoming": "Entrant",
    "missed": "Manqué (entrant)",
    "outgoing": "Sortant",
    "": "?",
}


def parse_call_row(r: dict, own_line: str = "") -> dict:
    """Transforme une ligne brute du journal en entrée structurée.

    Règles :
      - le numéro à dénoncer vient de la colonne « Contactez » (l'appelant),
        jamais de la colonne « Numéro » (votre propre ligne) ;
      - seuls les appels entrants (reçus ou manqués) sont dénonçables ;
      - un « Contactez » alphanumérique est un contact enregistré (proche) et
        n'est pas dénonçable ;
      - un « Contactez » vide est un numéro masqué / non identifié."""
    contact = (r.get("contact") or "").strip()
    direction = r.get("direction") or ""
    own = (r.get("own") or "").strip()

    is_incoming = direction in ("incoming", "missed")
    answered = direction == "incoming"
    has_letter = bool(LETTER_RE.search(contact))
    digits = normalize_ch_number(contact)
    is_number = (not has_letter) and len(digits) >= 4

    spam_number = contact if is_number else ""
    # Ne jamais proposer votre propre ligne comme numéro indésirable.
    is_own = bool(spam_number) and normalize_ch_number(spam_number) in (
        normalize_ch_number(own),
        normalize_ch_number(own_line),
    )
    if is_own:
        spam_number = ""

    # Un appel entrant (reçu ou manqué) est dénonçable même si le numéro est
    # masqué : on le laisse sélectionnable, le numéro restera simplement à
    # compléter manuellement dans le formulaire.
    if has_letter:
        reason, selectable = "Contact enregistré", False
    elif not is_incoming:
        reason, selectable = "Appel sortant", False
    elif is_own:
        reason, selectable = "Votre numéro", False
    elif not digits:
        reason, selectable = "Numéro masqué", True
    else:
        reason, selectable = "Sélectionnable", True
    return {
        "date": r.get("date", ""),
        "time": r.get("time", ""),
        "duration": r.get("duration", ""),
        "direction": DIRECTION_FR.get(direction, "?"),
        "contact": contact,
        "spam_number": spam_number,
        "own_number": own or own_line,
        "answered": answered,
        "selectable": selectable,
        "reason": reason,
        "raw": " | ".join(
            v
            for v in [
                DIRECTION_FR.get(direction, "?"),
                contact,
                r.get("date", ""),
                r.get("time", ""),
                r.get("duration", ""),
                own,
            ]
            if v
        ),
    }


async def fetch_call_log(
    box_password: str, headed: bool = False, own_line: str = ""
) -> list[dict]:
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

        result = await page.evaluate(
            r"""() => {
                // Le journal d'appels est le <table> dont l'en-tête contient à la
                // fois « Contactez » et « Date ». Colonnes observées :
                //   Type | Contactez | Date | Heure | Durée | Numéro | Appeler
                const tables = Array.from(document.querySelectorAll('table'));
                let table = null, headers = [];
                for (const t of tables) {
                    const hs = Array.from(t.querySelectorAll(
                        'thead th, thead td, tr:first-child th, tr:first-child td'
                    )).map(h => h.innerText.trim());
                    if (hs.some(h => /contact/i.test(h)) && hs.some(h => /date/i.test(h))) {
                        table = t; headers = hs; break;
                    }
                }
                if (!table) return {error: 'table introuvable', headers: [], rows: []};
                const idx = re => headers.findIndex(h => re.test(h));
                const iContact = idx(/contact/i), iDate = idx(/date/i),
                      iTime = idx(/heure|time/i), iDur = idx(/dur/i), iNum = idx(/num/i);
                const cell = (tds, i) => (i >= 0 && i < tds.length) ? tds[i].innerText.trim() : '';
                const rows = [];
                for (const tr of table.querySelectorAll('tbody tr, tr')) {
                    const tds = Array.from(tr.querySelectorAll('td'));
                    if (tds.length < 4) continue;       // en-tête / lignes d'espacement
                    // Direction = classe de l'icône « sprite incoming/outgoing/missed-call ».
                    let direction = '';
                    const dirEl = tr.querySelector(
                        '[class*="incoming-call"], [class*="outgoing-call"], [class*="missed-call"]'
                    );
                    if (dirEl) {
                        const c = dirEl.className || '';
                        if (/incoming-call/.test(c)) direction = 'incoming';
                        else if (/missed-call/.test(c)) direction = 'missed';
                        else if (/outgoing-call/.test(c)) direction = 'outgoing';
                    }
                    const date = cell(tds, iDate);
                    if (!date) continue;                // pas une vraie ligne d'appel
                    rows.push({
                        direction,
                        contact: cell(tds, iContact),
                        date,
                        time: cell(tds, iTime),
                        duration: cell(tds, iDur),
                        own: cell(tds, iNum),
                    });
                }
                return {error: '', headers, rows};
            }"""
        )

        rows = result.get("rows", [])
        if not rows:
            debug_dir = Path(__file__).parent / "debug"
            debug_dir.mkdir(exist_ok=True)
            html = await page.content()
            (debug_dir / "calllog.html").write_text(html, encoding="utf-8")
            await page.screenshot(path=str(debug_dir / "calllog.png"), full_page=True)
            print(
                f"⚠️  Journal vide après scraping "
                f"({result.get('error') or 'aucune ligne'}). "
                f"HTML + capture sauvegardés dans {debug_dir}"
            )

        await browser.close()

    return [parse_call_row(r, own_line=own_line) for r in rows]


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

    cols = ("date", "time", "duration", "direction", "contact", "reason")
    headers = {
        "date": "Date",
        "time": "Heure",
        "duration": "Durée",
        "direction": "Type",
        "contact": "Contactez (appelant)",
        "reason": "Statut",
    }
    widths = {
        "date": 90, "time": 70, "duration": 80,
        "direction": 120, "contact": 190, "reason": 150,
    }
    tree = ttk.Treeview(frame, columns=cols, show="headings")
    for col in cols:
        tree.heading(col, text=headers[col])
        tree.column(col, width=widths[col], anchor=tk.W)
    tree.tag_configure("disabled", foreground="#999999")

    selectable_iids = {str(i) for i, c in enumerate(calls) if c.get("selectable")}
    first_ok: Optional[str] = None
    for idx, c in enumerate(calls):
        tag = "ok" if c.get("selectable") else "disabled"
        if c.get("selectable") and first_ok is None:
            first_ok = str(idx)
        tree.insert(
            "",
            tk.END,
            iid=str(idx),
            tags=(tag,),
            values=(c["date"], c["time"], c["duration"], c["direction"],
                    c["contact"], c["reason"]),
        )
    tree.pack(fill=tk.BOTH, expand=True)

    # Empêche la sélection des lignes non dénonçables (grisées).
    def enforce_selection(_e=None) -> None:
        kept = [i for i in tree.selection() if i in selectable_iids]
        if kept != list(tree.selection()):
            tree.selection_set(kept)
    tree.bind("<<TreeviewSelect>>", enforce_selection)

    if first_ok is not None:
        tree.selection_set(first_ok)
        tree.focus(first_ok)
        tree.see(first_ok)

    hint = ttk.Label(
        root,
        padding=(10, 4),
        foreground="#555555",
        text=("Seuls les appels entrants (reçus ou manqués) non enregistrés dans "
              "vos contacts sont dénonçables — y compris numéro masqué (lignes en "
              "noir). Les numéros masqués sont à compléter à la main."),
    )
    hint.pack(fill=tk.X)

    def on_ok() -> None:
        sel = tree.selection()
        if not sel or sel[0] not in selectable_iids:
            messagebox.showwarning(
                "Sélection",
                "Veuillez choisir un appel entrant dénonçable (en noir).",
            )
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

# Profil de navigateur dédié (séparé de votre navigation habituelle). Il
# mémorise le cookie de la « vérification de sécurité » d'eform.admin.ch d'une
# exécution à l'autre : passez-la une fois, les fois suivantes sont directes.
BROWSER_PROFILE_DIR = Path(__file__).parent / ".browser_profile"

# Ordre de préférence : un VRAI navigateur installé (Edge, puis Chrome) passe la
# vérification de sécurité anti-robot ; le Chromium intégré, lui, est souvent
# bloqué. On retombe dessus seulement en dernier recours.
_BROWSER_CHANNELS = [("msedge", "Edge"), ("chrome", "Chrome"), (None, "Chromium intégré")]

# On masque `navigator.webdriver` pour que l'app affiche le captcha au lieu
# d'envoyer un jeton factice (cf. logique interne du formulaire eForm).
_HIDE_WEBDRIVER = "Object.defineProperty(navigator, 'webdriver', {get: () => false})"

# `chromium_sandbox=True` : Playwright passe sinon `--no-sandbox`, ce qui
# déclenche l'avertissement « unsupported command-line flag » d'Edge/Chrome.


async def launch_seco_context(p, headless: bool):
    """Ouvre un vrai navigateur pour le formulaire SECO.

    Renvoie (context, libellé). On tente d'abord un profil PERSISTANT (qui
    mémorise la vérification de sécurité d'une fois sur l'autre) ; s'il est
    verrouillé (autre fenêtre ouverte, lock résiduel), on retombe sur un profil
    TEMPORAIRE — moins pratique mais robuste."""
    BROWSER_PROFILE_DIR.mkdir(exist_ok=True)
    last_exc: Optional[Exception] = None

    # 1) Profil persistant (mémorise le cookie de la vérification de sécurité).
    for channel, label in _BROWSER_CHANNELS:
        try:
            context = await p.chromium.launch_persistent_context(
                str(BROWSER_PROFILE_DIR),
                channel=channel,
                headless=headless,
                chromium_sandbox=True,
                ignore_https_errors=True,
                locale="fr-CH",
                no_viewport=True,
            )
        except Exception as exc:
            last_exc = exc
            continue
        await context.add_init_script(_HIDE_WEBDRIVER)
        return context, label

    # 2) Repli : profil temporaire (robuste si le profil dédié est verrouillé).
    for channel, label in _BROWSER_CHANNELS:
        try:
            browser = await p.chromium.launch(
                channel=channel, headless=headless, chromium_sandbox=True
            )
            context = await browser.new_context(
                ignore_https_errors=True, locale="fr-CH", no_viewport=True
            )
        except Exception as exc:
            last_exc = exc
            continue
        await context.add_init_script(_HIDE_WEBDRIVER)
        return context, label

    raise RuntimeError(
        f"Aucun navigateur disponible (Edge / Chrome / Chromium) : {last_exc}"
    )


async def close_seco_context(context) -> None:
    """Ferme proprement le contexte (et le navigateur s'il est non persistant)."""
    browser = None
    try:
        browser = context.browser
    except Exception:
        browser = None
    try:
        await context.close()
    except Exception:
        pass
    if browser is not None:
        try:
            await browser.close()
        except Exception:
            pass


async def open_prefilled_seco(
    cfg: dict, call: dict, headless: bool = False, auto_close: bool = False
) -> None:
    person = derive_personal(cfg)
    own_number = call.get("own_number") or cfg.get("own_number", "")
    phone = person["phone"] or own_number
    spam_number = call.get("spam_number", "")
    date_value = parse_call_datetime(call.get("date", ""), call.get("time", ""))

    # --- helpers JS qui traversent le shadow DOM du composant eForm ----------
    JS_FILL_BY_LABEL = r"""
        (args) => {
            const [labelText, value, mode] = args;
            const norm = s => (s || '')
                .replace(/[’‘ʼ]/g, "'").replace(/\s+/g, ' ').toLowerCase().trim();
            const q = norm(labelText);
            const FILLABLE = el => {
                const t = (el.type || el.tagName).toLowerCase();
                return !['radio', 'checkbox', 'file', 'button', 'submit'].includes(t);
            };
            // Collect every label/legend across the shadow DOM, in document order.
            const labels = [];
            function dfs(node) {
                if (node.nodeType === 1) {
                    const tag = node.tagName.toLowerCase();
                    if (tag === 'label' || tag === 'legend') labels.push(node);
                    if (node.shadowRoot) for (const c of node.shadowRoot.childNodes) dfs(c);
                }
                for (const c of node.childNodes || []) dfs(c);
            }
            dfs(document.body);
            let match = null;
            for (const el of labels) {
                const lt = norm(el.innerText || el.textContent);
                const ok = mode === 'includes'
                    ? lt.includes(q) : (lt === q || lt.startsWith(q));
                if (ok) { match = el; break; }
            }
            if (!match) return {error: 'label not found'};
            // The matching field's <input>/<textarea> lives inside the SAME web
            // component (its host) as the label — sometimes in a further nested
            // shadow root. Search that host subtree WITH shadow piercing, so
            // collapsed steps elsewhere in the DOM can never be hit by mistake.
            const root = match.getRootNode();
            const start = (root && root.host) || match.parentElement || match;
            const queue = [start];
            while (queue.length) {
                const el = queue.shift();
                if (el.nodeType === 1) {
                    if ((el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') && FILLABLE(el)) {
                        const proto = el.tagName === 'TEXTAREA'
                            ? window.HTMLTextAreaElement.prototype
                            : window.HTMLInputElement.prototype;
                        const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
                        setter.call(el, value);
                        el.dispatchEvent(new Event('input', {bubbles: true}));
                        el.dispatchEvent(new Event('change', {bubbles: true}));
                        el.dispatchEvent(new Event('blur', {bubbles: true}));
                        return {ok: true};
                    }
                    if (el.shadowRoot) for (const c of el.shadowRoot.children) queue.push(c);
                }
                for (const c of el.children || []) queue.push(c);
            }
            return {error: 'no input for label'};
        }
    """

    JS_CLICK_RADIO = r"""
        (id) => {
            let found = null;
            function dfs(node) {
                if (found) return;
                if (node.nodeType === 1) {
                    if (node.id === id) { found = node; return; }
                    if (node.shadowRoot) for (const c of node.shadowRoot.childNodes) dfs(c);
                }
                for (const c of node.childNodes || []) dfs(c);
            }
            dfs(document.body);
            if (!found) return {error: 'radio id not found'};
            found.checked = true;
            found.click();
            found.dispatchEvent(new Event('change', {bubbles: true}));
            return {ok: true};
        }
    """

    # Ouvre une liste déroulante (isceco-dropdown, ex. « Pays ») via le label.
    JS_OPEN_DROPDOWN = r"""
        (labelText) => {
            const norm = s => (s || '').replace(/\s+/g, ' ').toLowerCase().trim();
            const q = norm(labelText);
            const labels = [];
            function dfs(n) {
                if (n.nodeType === 1) {
                    const t = n.tagName.toLowerCase();
                    if (t === 'label' || t === 'legend') labels.push(n);
                    if (n.shadowRoot) for (const c of n.shadowRoot.childNodes) dfs(c);
                }
                for (const c of n.childNodes || []) dfs(c);
            }
            dfs(document.body);
            const lab = labels.find(l => norm(l.innerText || l.textContent).startsWith(q));
            if (!lab) return {error: 'label not found'};
            const host = (lab.getRootNode() && lab.getRootNode().host) || lab.parentElement;
            const queue = [host];
            while (queue.length) {
                const el = queue.shift();
                if (el.nodeType === 1) {
                    if (el.tagName === 'INPUT') {
                        el.scrollIntoView({block: 'center'});
                        el.focus();
                        el.click();
                        return {ok: true};
                    }
                    if (el.shadowRoot) for (const c of el.shadowRoot.children) queue.push(c);
                }
                for (const c of el.children || []) queue.push(c);
            }
            return {error: 'no input for label'};
        }
    """

    async def fill(label: str, value: str, mode: str = "prefix") -> None:
        if not value:
            return
        try:
            res = await page.evaluate(JS_FILL_BY_LABEL, [label, value, mode])
            if res.get("ok"):
                print(f"  ✓ {label}: {value}")
            else:
                print(f"  ⚠️  {label}: {res.get('error')}")
        except Exception as exc:
            print(f"  ⚠️  {label}: {exc}")

    async def click_radio(radio_id: str, descr: str) -> None:
        try:
            res = await page.evaluate(JS_CLICK_RADIO, radio_id)
            if res.get("ok"):
                print(f"  ✓ {descr}")
            else:
                print(f"  ⚠️  {descr}: {res.get('error')}")
        except Exception as exc:
            print(f"  ⚠️  {descr}: {exc}")

    async def select_dropdown(label: str, option: str) -> None:
        """Sélectionne une option dans une liste déroulante (ex. « Pays »).
        Indispensable pour les champs isceco-dropdown : y écrire le texte
        directement ne valide pas le champ (erreur à l'envoi)."""
        if not option:
            return
        try:
            res = await page.evaluate(JS_OPEN_DROPDOWN, label)
            if not res.get("ok"):
                print(f"  ⚠️  {label}: {res.get('error')}")
                return
            await page.wait_for_timeout(600)
            await page.get_by_text(option, exact=True).first.click(timeout=5000)
            print(f"  ✓ {label}: {option}")
        except Exception as exc:
            print(f"  ⚠️  {label}: {exc}")

    async def click_continue(next_marker: str) -> bool:
        """Clique « Continuer » et attend l'apparition du marqueur de l'étape suivante."""
        try:
            await page.get_by_role("button", name="Continuer").first.click(timeout=8000)
        except Exception as exc:
            print(f"  ⚠️  Impossible de cliquer sur « Continuer » ({exc}).")
            return False
        try:
            await page.get_by_text(next_marker, exact=False).first.wait_for(
                state="visible", timeout=10000
            )
        except PWTimeout:
            print(f"  ⚠️  L'étape suivante (« {next_marker} ») n'est pas apparue.")
            return False
        return True

    async with async_playwright() as p:
        context, browser_label = await launch_seco_context(p, headless)
        page = context.pages[0] if context.pages else await context.new_page()
        print(f"→ Ouverture du formulaire SECO dans {browser_label}…")
        # NB : on n'attend PAS `networkidle` — la vérification de sécurité garde
        # le réseau actif et ferait expirer l'attente. La navigation elle-même est
        # tolérante aux erreurs ; c'est la boucle ci-dessous qui décide.
        try:
            await page.goto(SECO_URL, wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:
            print(f"  (chargement initial: {exc})")

        # Le formulaire eForm est protégé par une « vérification de sécurité »
        # anti-robot et son backend peut être momentanément indisponible. On
        # attend que le formulaire se charge réellement (jusqu'à 120 s, le temps
        # de franchir la vérification — manuellement si une fenêtre s'affiche),
        # sinon on s'arrête proprement plutôt que de remplir un formulaire vide.
        loaded = False
        for _ in range(120):
            try:
                cb0 = page.get_by_role("checkbox").first
                if await cb0.count() and await cb0.is_visible():
                    loaded = True
                    break
            except Exception:
                pass
            await page.wait_for_timeout(1000)
        if not loaded:
            # Diagnostic précis : on lit le texte affiché pour distinguer une
            # panne backend, une vérification de sécurité, ou une connexion exigée.
            try:
                txt = (await page.inner_text("body"))[:4000].lower()
            except Exception:
                txt = ""
            if "application is not available" in txt or "not available" in txt:
                cause = ("le service eform.admin.ch est momentanément indisponible "
                         "(panne serveur / 503). Réessayez plus tard.")
            elif "vérification de sécurité" in txt or "sécurité" in txt:
                cause = ("la vérification de sécurité n'a pas été franchie. Laissez "
                         "la fenêtre se terminer (ou résolvez-la), puis relancez.")
            elif "connecté" in txt or "autorisation" in txt:
                cause = ("le formulaire demande une connexion / des autorisations "
                         "(souvent affiché quand le backend est en panne). Réessayez plus tard.")
            else:
                cause = ("le formulaire ne s'est pas affiché (vérification de "
                         "sécurité ou service indisponible). Réessayez plus tard.")
            print(f"⚠️  Le formulaire SECO ne s'est pas chargé : {cause}")
            if not (auto_close or headless):
                print("   Appuyez sur ENTRÉE pour fermer le navigateur.")
                await asyncio.get_event_loop().run_in_executor(None, input)
            await close_seco_context(context)
            return

        print("Pré-remplissage du formulaire SECO (eForm)…")

        # --- Étape 0 : Page d'accueil — accepter la note de confidentialité ---
        try:
            cb = page.get_by_role("checkbox").first
            await cb.check(force=True, timeout=5000)
            print("  ✓ Consentement (traitement des informations)")
        except Exception as exc:
            print(f"  ⚠️  Consentement: {exc}")
        if not await click_continue("Appels publicitaires"):
            print("  ⚠️  Arrêt de la navigation automatique. À compléter manuellement.")

        # --- Étape 1 : Type de réclamation — « Appels publicitaires » ---------
        await click_radio("artDerBeschwerde-1", "Type de réclamation → Appels publicitaires")
        await click_continue("Personne physique")

        # --- Étape 2 : Réclamation déposée par — personne physique + adresse --
        await click_radio(
            "eingereichtVon.beschwerdeEingereichtVonAuswahl-1",
            "Réclamation déposée par → Personne physique",
        )
        await page.wait_for_timeout(400)
        await fill("Prénom", person["first_name"])
        await fill("Nom", person["last_name"])
        await fill("Rue", person["street"])
        await fill("Numéro", person["street_number"])
        await fill("NPA", person["npa"])
        await fill("Localité", person["city"])
        await fill("Canton", person["canton"])
        await select_dropdown("Pays", person["country"])
        await fill("Téléphone", phone)
        await fill("Email", person["email"])
        await click_continue("Date de l’appel")

        # --- Étape 3 : Détails de l'appel publicitaire ------------------------
        # Mon numéro n'était pas inscrit dans l'annuaire (comme l'ancien script).
        await click_radio(
            "unerbetenenWerbeanrufen.rufnummerImTelefonVerzeichnis-1",
            "Mon numéro → pas inscrit dans l'annuaire",
        )

        # Numéro de l'appelant : choisir le type puis remplir le champ révélé.
        num_type = classify_number_type(spam_number)
        if num_type and spam_number:
            try:
                await page.get_by_placeholder("Veuillez").first.click(timeout=5000)
                await page.wait_for_timeout(400)
                await page.get_by_text(num_type, exact=False).first.click(timeout=5000)
                await page.wait_for_timeout(600)
                print(f"  ✓ Type de numéro de téléphone: {num_type}")
                # « (Format » est propre au libellé du champ numéro (« Numéro
                # mobile (Format : 07x xxx xx xx)* »). On évite « Format » seul
                # qui se retrouve dans « inFORMATions » d'autres libellés.
                await fill("(Format", format_swiss_number(spam_number), mode="includes")
            except Exception as exc:
                print(f"  ⚠️  Numéro de l'appelant ({num_type}): {exc}")
        elif spam_number:
            print(f"  ⚠️  Type de numéro indéterminé pour {spam_number} — à compléter.")
        else:
            print("  ⚠️  Numéro de l'appelant masqué / non identifié — "
                  "à compléter manuellement si possible.")

        # Éventuellement : entreprise / adresse de l'appelant (inconnues de la
        # box, mais renseignables via le journal `call`).
        await fill("Éventuellement entreprise", call.get("company", ""))
        await fill("Éventuellement adresse", call.get("caller_address", ""))

        # Date de l'appel
        if date_value:
            await fill("Date de l’appel", date_value)
        else:
            print("  ⚠️  Date/heure non reconnue — à compléter manuellement.")

        # J'ai répondu à l'appel : Oui si l'appel a été décroché (entrant),
        # Non s'il a été manqué.
        answered = call.get("answered", True)
        await click_radio(
            "unerbetenenWerbeanrufen.anrufVonMirEntgegengenommen-1" if answered
            else "unerbetenenWerbeanrufen.anrufVonMirEntgegengenommen-2",
            f"J'ai répondu à l'appel → {'Oui' if answered else 'Non'}",
        )

        # J'autorise le SECO à vérifier auprès de l'opérateur → Oui
        await click_radio(
            "unerbetenenWerbeanrufen.ermaechtigung-1",
            "J'autorise le SECO → Oui",
        )

        # Commentaire : on garde une trace de l'appel d'origine.
        comment = call.get("raw", "")
        if comment:
            note = "Appel indésirable. "
            if not spam_number:
                note += "Numéro de l'appelant masqué / non identifié. "
            await fill(
                "Commentaire",
                f"{note}Journal de la box : {comment}",
                mode="includes",
            )

        print(
            "\n✅ Formulaire pré-rempli dans le navigateur.\n"
            "   À faire vous-même : « L'appel concernait une caisse maladie »,\n"
            "   d'éventuelles pièces jointes, l'aperçu, puis l'envoi. Au moment de\n"
            "   l'envoi, une fenêtre captcha s'affiche : résolvez-la pour valider.\n"
            "   Appuyez sur ENTRÉE ici pour fermer le navigateur."
        )
        if auto_close:
            debug_dir = Path(__file__).parent / "debug"
            debug_dir.mkdir(exist_ok=True)
            await page.screenshot(
                path=str(debug_dir / "seco_prefilled.png"), full_page=True
            )
        else:
            await asyncio.get_event_loop().run_in_executor(None, input)
        await close_seco_context(context)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


async def main() -> None:
    cfg = load_config()

    own_line = cfg.get("own_number", "")
    print("→ Connexion à la box et récupération du journal d'appels (headless)…")
    try:
        calls = await fetch_call_log(cfg["box_password"], headed=False, own_line=own_line)
    except Exception as exc:
        print(f"⚠️  Échec en mode headless ({exc}). Nouvelle tentative en mode visible…")
        calls = await fetch_call_log(cfg["box_password"], headed=True, own_line=own_line)

    n_ok = sum(1 for c in calls if c.get("selectable"))
    print(f"→ {len(calls)} appel(s) récupéré(s), dont {n_ok} entrant(s) dénonçable(s).")
    chosen = pick_call_gui(calls)
    if not chosen:
        print("Annulé.")
        return

    print(
        f"→ Appel sélectionné: {chosen.get('spam_number')} "
        f"le {chosen.get('date')} {chosen.get('time')}"
    )
    try:
        await open_prefilled_seco(cfg, chosen)
    except Exception as exc:
        print(
            f"\n⚠️  Le pré-remplissage SECO a échoué ({type(exc).__name__}: {exc}).\n"
            "   Le service eform.admin.ch est peut-être indisponible ou la\n"
            "   vérification de sécurité n'a pas pu être franchie. Réessayez plus tard."
        )


if __name__ == "__main__":
    asyncio.run(main())
