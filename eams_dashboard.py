
import asyncio, sys
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

import io, os, time, re, subprocess
import streamlit as st
import pandas as pd
from playwright.async_api import async_playwright

# Streamlit Community Cloud: browser binary install ko Streamlit resource cache mein rakhein.
# System libraries packages.txt se install hoti hain.
@st.cache_resource
def ensure_playwright_browser():
    try:
        subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            check=True,
            timeout=300,
            capture_output=True,
            text=True,
        )
    except Exception as exc:
        raise RuntimeError(
            "Chromium install nahi ho saka. Streamlit Cloud build logs aur packages.txt check karein: "
            + str(exc)
        ) from exc


START_URL = ("https://eams.dwc.ca.gov/WebEnhancement/"
             "RequesterInformationCaptureScreen.jsp?logout=out")

COLUMNS = [
    "Lien Reservation Number", "EAMS Case Number", "Lien Filed Date",
    "DOI", "Next Hearing Date", "Lien Amount", "Lien Fee Status",
    "Lien Fee Payment Date", "Injured Worker Name", "Lien Claimant Name",
    "DWC Proceeding Status",
]

DISPLAY_ORDER = [
    "Searched", "Lien Reservation Number", "EAMS Case Number", "DOI", "Employer",
    "Assigned Judge", "Body Part 1", "Body Part 2",
    "Injured Worker Name", "DOB (file se)", "Lien Claimant Name", "Lien Filed Date",
    "Lien Amount", "Lien Fee Status", "Lien Fee Payment Date", "Next Hearing Date",
    "DWC Proceeding Status",
]

# Case detail se aane wali cheezein: (cache key, dashboard column)
DETAIL_FIELDS = [("Employer", "Employer"), ("Judge", "Assigned Judge"),
                 ("Body Part 1", "Body Part 1"), ("Body Part 2", "Body Part 2")]
CACHE_VERSION = 4   # purana cache dobara fetch karwane ke liye

MODE_SATH = "Sath saath (Lien + Employer/DOI ek hi run mein)"
MODE_ALAG = "Alag (pehle Lien, Employer/DOI baad mein button se)"


# ---------------- JS snippets ----------------
FIND_INPUT_JS = r"""
(kind) => {
  const norm = s => (s || '').toLowerCase().replace(/[^a-z0-9]/g, '');
  document.querySelectorAll('[data-eams]').forEach(e => e.removeAttribute('data-eams'));
  const vis = e => {
    const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const inputs = Array.from(document.querySelectorAll(
      "input[type='text'], input:not([type])")).filter(vis);
  const want = kind === 'lien' ? 'lienreservation' : 'eamscase';
  const info = {method: '', inputs: inputs.map(e => ({id: e.id, name: e.name})),
                labels: [], count: inputs.length};
  let found = null;

  for (const el of inputs) {
    const t = norm(el.id) + '|' + norm(el.name);
    if (t.includes(want) && !t.includes('claimant')) { found = el; info.method = 'id/name'; break; }
  }

  if (!found) {
    const tags = 'td,th,label,span,div,b,strong,font,p,legend,a,i,em';
    const labels = Array.from(document.querySelectorAll(tags)).filter(el => {
      const t = norm(el.innerText);
      if (!t || t.length > 40 || !t.includes(want)) return false;
      if (Array.from(el.children).some(c => norm(c.innerText).includes(want))) return false;
      return vis(el);
    });
    info.labels = labels.map(l => (l.innerText || '').trim());
    let best = null, bestScore = 1e9;
    for (const lb of labels) {
      const lr = lb.getBoundingClientRect();
      for (const el of inputs) {
        const r = el.getBoundingClientRect();
        let score = 1e9;
        const dy = r.top - lr.bottom;
        if (dy >= -8 && dy <= 90 && Math.abs(r.left - lr.left) <= 250) {
          score = Math.abs(r.left - lr.left) + dy * 2;
        } else if (Math.abs(r.top - lr.top) < 22 && r.left >= lr.right - 6) {
          score = (r.left - lr.right) + 40;
        }
        if (score < bestScore) { bestScore = score; best = el; }
      }
    }
    if (best && bestScore < 1e8) { found = best; info.method = 'label position'; }
  }

  if (!found && /lien search criteria/i.test(document.body.innerText)) {
    const idx = kind === 'lien' ? 2 : 1;
    if (inputs.length > idx) { found = inputs[idx]; info.method = 'tarteeb (index ' + idx + ')'; }
  }

  if (found) found.setAttribute('data-eams', '1');
  info.found = !!found;
  return info;
}
"""

EXTRACT_JS = r"""
() => {
  let best = [];
  for (const t of document.querySelectorAll('table')) {
    const rows = Array.from(t.querySelectorAll('tbody tr'))
      .map(tr => Array.from(tr.querySelectorAll('td'))
        .map(td => td.innerText.replace(/\s+/g, ' ').trim()))
      .filter(r => r.length >= 8);
    if (rows.length > best.length) best = rows;
  }
  return best;
}
"""

# Case detail / General case information: DOI, Employer, Assigned judge, Body parts
# Teen tareeqe: (1) header row + value row, (2) label | value ek hi row mein,
# (3) poore page ke text mein "Label: value" dhoondna.
DETAIL_JS = r"""
() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const strip = s => clean(s).toLowerCase().replace(/[:\uFF1A]\s*$/, '');
  const KNOWN = ['eams case number', 'eams case no', 'date of injury', 'injury date', 'doi',
                 'employer', 'assigned judge', 'judge', 'role', 'name', 'county', 'venue',
                 'case status', 'status', 'office', 'dwc', 'participants', 'archived', 'deu',
                 'case location', 'injured worker first name', 'injured worker last name',
                 'view events'];
  const rows = [], bodies = [];
  const pairs = {doi: '', employer: '', judge: ''};
  const addBody = v => { if (v && !bodies.includes(v)) bodies.push(v); };

  for (const tr of document.querySelectorAll('tr')) {
    const cells = Array.from(tr.children);
    const heads = cells.map(c => strip(c.innerText));

    // (2) label | value ek hi row mein
    for (let i = 0; cells.length <= 3 && i < cells.length - 1; i++) {
      const h = heads[i], v = clean(cells[i + 1].innerText);
      if (!v || KNOWN.includes(strip(v)) || /^body part\s*\d*$/i.test(v)) continue;
      if (/^body part\s*\d+$/.test(h)) addBody(v);
      else if (h === 'employer' && !pairs.employer) pairs.employer = v;
      else if ((h === 'assigned judge' || h === 'judge') && !pairs.judge) pairs.judge = v;
      else if ((h === 'date of injury' || h === 'injury date' || h === 'doi') && !pairs.doi) pairs.doi = v;
    }

    if (heads.includes('role')) continue;
    if (cells.length >= 1 && /^body part\s*\d+/.test(heads[0])) continue;

    // (1) header row + neeche value row
    const nx = tr.nextElementSibling;
    if (!nx) continue;
    const vals = Array.from(nx.children).map(c => clean(c.innerText));
    const rec = {case: '', doi: '', employer: '', judge: ''};
    heads.forEach((h, i) => {
      if (h === 'eams case number' || h === 'eams case no') rec.case = vals[i] || '';
      if (h === 'date of injury' || h === 'injury date') rec.doi = vals[i] || '';
      if (h === 'employer') rec.employer = vals[i] || '';
      if (h === 'assigned judge') rec.judge = vals[i] || '';
    });
    if (rec.case || rec.doi || rec.employer || rec.judge) rows.push(rec);
  }

  // (3) poore page ke text mein "Label: value"
  const txt = document.body.innerText || '';
  const grab = re => { const m = txt.match(re); return m ? clean(m[1]) : ''; };
  if (!pairs.judge) pairs.judge = grab(/Assigned Judge\s*:\s*([^\n\t]+)/i);
  if (!pairs.employer) pairs.employer = grab(/Employer\s*:\s*([^\n\t]+)/i);
  if (!pairs.doi) pairs.doi = grab(/Date of Injury\s*:\s*([^\n\t]+)/i);
  const bre = /Body Part\s*\d+\s*:\s*([^\n\t]+)/gi;
  let bm;
  while ((bm = bre.exec(txt)) !== null) addBody(clean(bm[1]));

  const parts = [];
  for (const tr of document.querySelectorAll('tr')) {
    const cells = Array.from(tr.children).map(c => clean(c.innerText));
    if (cells.length >= 2 && cells[1].toUpperCase() === 'EMPLOYER' && cells[0])
      parts.push(cells[0]);
  }
  return {rows: rows, participants: parts, bodies: bodies, pairs: pairs,
          isDetail: /case detail information/i.test(txt)};
}
"""


# ---------------- Page helpers (async) ----------------
async def settle(page, t=6000):
    try:
        await page.wait_for_load_state("networkidle", timeout=t)
    except Exception:
        pass


async def go_to_new_search(page):
    for sel in ("#returnToSearchButton",
                "input[value='New Search']:visible",
                "button:has-text('New Search'):visible"):
        loc = page.locator(sel)
        try:
            if await loc.count() > 0 and await loc.first.is_visible():
                await loc.first.click()
                await settle(page)
                return
        except Exception:
            continue


async def switch_tab(page, name):
    for loc in (page.get_by_role("tab", name=name),
                page.get_by_text(name, exact=True),
                page.locator(f"a:has-text('{name}')")):
        try:
            if await loc.count() > 0 and await loc.first.is_visible():
                await loc.first.click()
                await settle(page)
                await page.wait_for_timeout(300)
                return True
        except Exception:
            continue
    return False


async def ensure_lien_tab(page):
    await go_to_new_search(page)
    await switch_tab(page, "Lien Search")
    await page.wait_for_timeout(300)


async def find_input(page, search_type):
    kind = "lien" if search_type == "Lien Reservation" else "case"
    res = await page.evaluate(FIND_INPUT_JS, kind)
    return (page.locator("[data-eams='1']").first if res["found"] else None), res


async def click_search(page):
    for sel in ("input[type='submit'][value='Search']:visible",
                "input[type='button'][value='Search']:visible",
                "button:text-is('Search'):visible",
                "input[value='Search' i]:visible",
                "button:has-text('Search'):visible"):
        loc = page.locator(sel)
        if await loc.count() > 0:
            await loc.first.click()
            return
    raise RuntimeError("Visible 'Search' button nahi mila.")


async def wait_for_results(page, timeout=25):
    end = time.time() + timeout
    while time.time() < end:
        try:
            has_heading = await page.get_by_text("Lien Search Results").count() > 0
            has_rows = await page.evaluate(EXTRACT_JS)
            if has_heading and has_rows:
                return True
        except Exception:
            pass
        await asyncio.sleep(0.5)
    return False


async def extract_results(page):
    try:
        sel = page.locator("select[name$='_length']").first
        opts = await sel.locator("option").evaluate_all("els => els.map(e => e.value)")
        await sel.select_option("100" if "100" in opts else opts[-1])
        await page.wait_for_timeout(600)
    except Exception:
        pass
    rows = await page.evaluate(EXTRACT_JS)
    if not rows:
        return pd.DataFrame()
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    cols = COLUMNS if width == len(COLUMNS) else [f"Col {i+1}" for i in range(width)]
    return pd.DataFrame(rows, columns=cols)


async def session_dead(page):
    try:
        txt = (await page.inner_text("body")).lower()
    except Exception:
        return False
    return ("requester information capture" in txt or "session has ended" in txt
            or "session expired" in txt)


async def make_info(page, reason, inputs=None, trace=None):
    d = {"reason": reason, "url": "", "trace": trace or [], "text": "",
         "shot": None, "inputs": inputs or {}}
    try:
        d["url"] = page.url
    except Exception:
        pass
    try:
        d["text"] = (await page.inner_text("body"))[:1500]
    except Exception:
        pass
    try:
        d["shot"] = await page.screenshot(full_page=True)
    except Exception:
        pass
    return d


# ---------------- Lien search ----------------
async def search_lien(page, number, kind):
    """Return: (DataFrame, debug_info ya None)"""
    diag = {}
    for attempt in range(2):
        await ensure_lien_tab(page)
        box, diag = await find_input(page, kind)
        if box is None:
            continue
        await box.fill(number)
        await click_search(page)
        await settle(page)
        if await wait_for_results(page):
            await asyncio.sleep(0.6)
            return await extract_results(page), None
    reason = "Koi result nahi mila / box nahi mila"
    if await session_dead(page):
        reason = "SESSION"
    return pd.DataFrame(), await make_info(page, reason, diag)


# ---------------- Case detail ----------------
async def wait_for_detail(page, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if (await page.get_by_text("General case information").count() > 0 or
                    await page.get_by_text("Case detail information").count() > 0):
                return True
        except Exception:
            pass
        await asyncio.sleep(0.4)
    return False


async def read_detail(page):
    try:
        return await page.evaluate(DETAIL_JS)
    except Exception:
        return None


async def wait_for_detail_data(page, timeout=10):
    """Tab tak ruko jab tak page par 'Case detail information' na aa jaye."""
    end = time.time() + timeout
    while time.time() < end:
        d = await read_detail(page)
        if d and d.get("isDetail"):
            return d
        await asyncio.sleep(0.4)
    return None


async def goto_detail_page(page, case_no, trace):
    """Case Search -> case number -> Search -> (View cases) -> 'View case detail' -> detail page.
    Return: DETAIL_JS ka data ya None."""
    try:
        await go_to_new_search(page)
        ok = await switch_tab(page, "Case Search")
        trace.append(f"'Case Search' tab click = {ok}")
        box, info = await find_input(page, "EAMS Case")
        trace.append(f"case number box mila = {box is not None} (method = {info.get('method')})")
        if box is None:
            return None
        await box.fill(case_no)
        await click_search(page)
        await settle(page)
        await page.wait_for_timeout(800)
        want = norm_case(case_no)

        for step in range(3):
            d = await wait_for_detail_data(page, 3 if step == 0 else 2)
            if d:
                trace.append("Case detail page khuli")
                return d

            link = page.locator("a:has-text('View case detail'):visible")
            n = await link.count()
            trace.append(f"'View case detail' links = {n}")
            if n > 0:
                for i in range(min(n, 15)):
                    await link.nth(i).click()
                    await settle(page)
                    d = await wait_for_detail_data(page, 10)
                    if d is None:
                        trace.append(f"link {i + 1}: detail page nahi khuli")
                        return None
                    if n == 1 or any(norm_case(r["case"]) == want for r in d.get("rows", [])):
                        return d
                    trace.append(f"link {i + 1}: case number match nahi hua, agla try")
                    prev = page.locator("input[value='Previous']:visible")
                    if await prev.count() == 0:
                        return None
                    await prev.first.click()
                    await settle(page)
                    await page.wait_for_timeout(500)
                return None

            more = page.locator("a:has-text('View cases'):visible")
            m = await more.count()
            trace.append(f"'View cases' links = {m}")
            if m == 0:
                return None
            await more.first.click()
            await settle(page)
            await page.wait_for_timeout(500)
    except Exception as e:
        trace.append(f"Error: {e}")
    return None


def norm_case(s):
    return "".join(ch for ch in (s or "").upper() if ch.isalnum())


def pick_detail(data, case_no):
    rows = data.get("rows", [])
    pairs = data.get("pairs", {}) or {}
    want = norm_case(case_no)
    chosen = next((r for r in rows if norm_case(r["case"]) == want
                   and (r["doi"] or r["employer"] or r["judge"])), None)

    def first(key):
        return next((r[key] for r in rows if r[key]), "")

    doi = (chosen["doi"] if chosen and chosen["doi"] else first("doi")) or pairs.get("doi", "")
    emp = (chosen["employer"] if chosen and chosen["employer"] else first("employer")) \
        or pairs.get("employer", "")
    judge = (chosen["judge"] if chosen and chosen["judge"] else first("judge")) \
        or pairs.get("judge", "")
    if not emp and data.get("participants"):
        emp = "; ".join(data["participants"][:3])
    bodies = data.get("bodies", [])
    return {"DOI": doi, "Employer": emp, "Judge": judge,
            "Body Part 1": bodies[0] if bodies else "",
            "Body Part 2": "; ".join(bodies[1:]) if len(bodies) > 1 else ""}


def merge_detail(res, new):
    for k, v in new.items():
        if v and not res.get(k):
            res[k] = v


async def lookup_case(page, case_no):
    """Return: (dict DOI/Employer/Judge/Body Part 1/2, debug_info ya None)
    Assigned Judge website par khali ho sakta hai, ye theek hai."""
    trace = []
    empty = {"DOI": "", "Employer": "", "Judge": "", "Body Part 1": "", "Body Part 2": ""}
    try:
        data = await goto_detail_page(page, case_no, trace)
        if data:
            res = pick_detail(data, case_no)
            trace.append(f"Natija: {res}")
            if any(res.values()):
                res["v"] = CACHE_VERSION
                return res, None
            trace.append("Detail page khuli lekin kuch parse nahi hua")
            try:
                trace.append("TEXT: " + (await page.inner_text("body"))[:700])
            except Exception:
                pass
        reason = "SESSION" if await session_dead(page) else "Case detail nahi mili"
        return empty, await make_info(page, reason, trace=trace)
    except Exception as e:
        trace.append(f"Error: {e}")
        return empty, await make_info(page, f"Error: {e}", trace=trace)
    finally:
        try:
            await ensure_lien_tab(page)
        except Exception:
            pass


def has_details(cases, case):
    return cases.get(case, {}).get("v") == CACHE_VERSION


# ---------------- Job runner (kai tabs ek saath) ----------------
class Run:
    def __init__(self, cases):
        self.cases = cases
        self.dfs = {}
        self.status = {}
        self.failures = []
        self.notes = []
        self.queued = set()
        self.done = 0
        self.total = 0
        self.bar = None
        self.abort = False

    def push(self, queue, task):
        if task[0] == "case":
            c = task[1]
            if not c or c in self.queued or has_details(self.cases, c):
                return
            self.queued.add(c)
        self.total += 1
        queue.put_nowait(task)

    def tick(self, text=None):
        if self.bar is not None:
            self.bar.progress(min(self.done / max(self.total, 1), 1.0),
                              text=text or f"{self.done}/{self.total} mukammal")


async def process(task, page, queue, run, sync_cases):
    if task[0] == "lien":
        _, idx, q, kind, dob = task
        df, info = await search_lien(page, q, kind)
        if df.empty:
            run.status[(kind, q)] = {"Input": q, "Type": kind, "Records": 0, "Natija": "Nahi mila"}
            if info:
                if info.get("reason") == "SESSION":
                    run.abort = True
                run.failures.append((f"{kind} {q}", info))
        else:
            df.insert(0, "Searched", q)
            if dob:
                df["DOB (file se)"] = dob
            run.dfs[idx] = (q, kind, df)
            run.status[(kind, q)] = {"Input": q, "Type": kind, "Records": len(df), "Natija": "OK"}
            if sync_cases:
                for case in df["EAMS Case Number"].unique():
                    run.push(queue, ("case", case))
    else:
        _, case = task
        res, dbg = await lookup_case(page, case)
        if res.get("v") == CACHE_VERSION:
            run.cases[case] = res
        if dbg:
            if dbg.get("reason") == "SESSION":
                run.abort = True
            run.failures.append((f"Case detail {case}", dbg))


async def worker(page, queue, run, sync_cases):
    while True:
        task = await queue.get()
        name = f"{task[0]} {task[2] if task[0] == 'lien' else task[1]}"
        try:
            if run.abort:
                continue
            run.tick(f"{run.done}/{run.total}: {name}")
            await process(task, page, queue, run, sync_cases)
        except Exception as e:
            try:
                info = await make_info(page, f"Error: {e}")
            except Exception:
                info = {"reason": f"Error: {e}", "url": "", "trace": [], "text": "",
                        "shot": None, "inputs": {}}
            run.failures.append((name, info))
        finally:
            run.done += 1
            run.tick()
            queue.task_done()
        if not run.abort:
            await asyncio.sleep(1.2)


async def open_workers(ctx, base, n_tabs, notes):
    pages = [base]
    url = base.url
    for k in range(1, n_tabs):
        pg = None
        try:
            pg = await ctx.new_page()
            pg.set_default_timeout(20000)
            await pg.goto(url, wait_until="domcontentloaded")
            await settle(pg)
            box, _ = await find_input(pg, "Lien Reservation")
            if box is None:
                raise RuntimeError("search form nahi khuli (session/token masla)")
            pages.append(pg)
        except Exception as e:
            notes.append(f"Tab {k + 1} nahi chala ({e}). Kam tabs se chal raha hai.")
            if pg is not None:
                try:
                    await pg.close()
                except Exception:
                    pass
    return pages


# 
# ---------------- EAMS requester form (cloud browser) ----------------
# Values user dashboard par khud enter karega. Actual EAMS labels mukhtalif
# hon to aliases ko screenshot ke mutabiq adjust karna hoga.
REQUESTER_ALIASES = {
    "First Name": ["first name", "requester first name", "given name"],
    "Last Name": ["last name", "requester last name", "surname", "family name"],
    "Organization": ["organization", "organisation", "company", "firm"],
    "Address": ["address", "street address", "mailing address"],
    "City": ["city"],
    "State": ["state"],
    "ZIP": ["zip", "zip code", "postal code"],
    "Phone": ["phone", "telephone", "phone number"],
    "Email": ["email", "email address"],
}

async def fill_requester_form(page, requester):
    """Requester fields ko visible form labels/placeholders/name se match karke fill kare."""
    await page.goto(START_URL, wait_until="domcontentloaded", timeout=60000)
    await settle(page, 10000)

    body = (await page.locator("body").inner_text()).lower()
    # Agar site pehle hi search page par redirect kar de to form dobara na bharein.
    if "lien search criteria" in body or "lien search" in body and "requester information capture" not in body:
        return

    filled = []
    missing = []

    for field, aliases in REQUESTER_ALIASES.items():
        value = (requester.get(field) or "").strip()
        if not value:
            continue

        found = False
        for alias in aliases:
            pattern = re.compile(re.escape(alias), re.I)
            # Associated labels
            try:
                loc = page.get_by_label(pattern, exact=False)
                if await loc.count():
                    target = loc.first
                    if await target.is_visible():
                        tag = await target.evaluate("(e) => e.tagName.toLowerCase()")
                        if tag == "select":
                            await target.select_option(label=value)
                        else:
                            await target.fill(value)
                        found = True
                        break
            except Exception:
                pass

            # Placeholder/name/id fallback
            for selector in (
                f"input[placeholder*='{alias}' i]",
                f"input[name*='{alias}' i]",
                f"input[id*='{alias}' i]",
                f"textarea[placeholder*='{alias}' i]",
                f"textarea[name*='{alias}' i]",
            ):
                try:
                    target = page.locator(selector).first
                    if await target.count() and await target.is_visible():
                        await target.fill(value)
                        found = True
                        break
                except Exception:
                    continue
            if found:
                break

        if found:
            filled.append(field)
        else:
            missing.append(field)

    # Required visible controls check: unknown required fields ko silently submit na karein.
    required_empty = await page.locator(
        "input[required]:visible, select[required]:visible, textarea[required]:visible"
    ).evaluate_all("""els => els.filter(e => {
        if (e.type === 'checkbox' || e.type === 'radio') return !e.checked;
        return !String(e.value || '').trim();
    }).map(e => e.labels && e.labels.length
        ? e.labels[0].innerText.trim()
        : (e.getAttribute('aria-label') || e.name || e.id || e.type || e.tagName))""")

    if required_empty:
        raise RuntimeError(
            "EAMS requester form ke required fields abhi khali hain: "
            + ", ".join(required_empty)
            + ". Form ke actual labels/selectors verify karne honge."
        )

    if not filled:
        raise RuntimeError(
            "Requester form ke fields match nahi hue. EAMS form ka screenshot bhejein "
            "taake exact labels/selectors set kiye ja saken."
        )

    # Next / Continue submit
    next_candidates = (
        "input[type='submit'][value='Next' i]:visible",
        "input[type='button'][value='Next' i]:visible",
        "button:text-is('Next'):visible",
        "button:has-text('Next'):visible",
        "input[type='submit'][value='Continue' i]:visible",
        "button:text-is('Continue'):visible",
    )
    clicked = False
    for selector in next_candidates:
        try:
            loc = page.locator(selector)
            if await loc.count() and await loc.first.is_visible():
                await loc.first.click()
                clicked = True
                break
        except Exception:
            continue

    if not clicked:
        raise RuntimeError(
            "Requester form fill ho gaya lekin Next/Continue button nahi mila. "
            "EAMS form ka screenshot aur visible button text verify karein."
        )

    await settle(page, 15000)
    await page.wait_for_timeout(1000)
    after = (await page.locator("body").inner_text()).lower()
    if "requester information capture" in after and "lien search criteria" not in after:
        raise RuntimeError(
            "EAMS ne requester form accept nahi ki. Required field, validation, "
            "consent checkbox ya CAPTCHA ho sakta hai. Access control bypass na karein."
        )


async def execute(tasks, n_tabs, sync_cases, run, requester):
    ensure_playwright_browser()
    async with async_playwright() as p:
        # Streamlit Cloud/container environments: reduce Chromium shared-memory,
        # sandbox and GPU-related crashes. Keep browser/context alive until all workers finish.
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-extensions",
                "--no-zygote",
            ],
        )
        browser.on("disconnected", lambda: run.notes.append(
            "Chromium browser process disconnected unexpectedly."
        ))
        ctx = await browser.new_context(
            viewport={"width": 1365, "height": 900},
            ignore_https_errors=False,
        )
        base = await ctx.new_page()
        base.set_default_timeout(30000)
        base.set_default_navigation_timeout(90000)

        try:
            # First navigation retry handles transient DNS/TLS/remote-server delays.
            last_nav_error = None
            for attempt in range(1, 4):
                try:
                    await fill_requester_form(base, requester)
                    last_nav_error = None
                    break
                except Exception as nav_exc:
                    last_nav_error = nav_exc
                    if (not browser.is_connected()) or base.is_closed():
                        raise RuntimeError(
                            "Chromium navigation ke dauran browser/page band ho gaya. "
                            "Streamlit Cloud logs mein Chromium crash ya memory issue check karein. "
                            f"Original error: {nav_exc}"
                        ) from nav_exc
                    if attempt < 3:
                        run.notes.append(
                            f"EAMS page navigation retry {attempt}/3: {nav_exc}"
                        )
                        await asyncio.sleep(attempt * 2)
            if last_nav_error is not None:
                raise RuntimeError(
                    f"EAMS requester page 3 attempts ke baad open nahi hua: {last_nav_error}"
                ) from last_nav_error
            await ensure_lien_tab(base)

            pages = await open_workers(ctx, base, n_tabs, run.notes)
            run.notes.append(f"{len(pages)} browser tab(s) se kaam hua.")

            queue = asyncio.Queue()
            for task in tasks:
                run.push(queue, task)
            run.tick("Shuru...")

            workers = [
                asyncio.create_task(worker(pg, queue, run, sync_cases))
                for pg in pages
            ]
            try:
                await queue.join()
            finally:
                for w in workers:
                    w.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
                for pg in pages[1:]:
                    try:
                        await pg.close()
                    except Exception:
                        pass
            run.tick("Mukammal")
        finally:
            try:
                if browser.is_connected():
                    await browser.close()
            except Exception as close_exc:
                run.notes.append(f"Browser cleanup warning: {close_exc}")

# ---------------- Input helpers (Excel + manual) ----------------
def clean_cell(v):
    s = "" if v is None else str(v).strip()
    if s.lower() in ("nan", "none", "nat"):
        return ""
    if s.endswith(".0") and s[:-2].isdigit():
        s = s[:-2]
    return s


def find_col(df, *keys):
    for c in df.columns:
        n = str(c).lower().replace("_", " ")
        if any(k in n for k in keys):
            return c
    return None


def df_to_jobs(df):
    case_c = find_col(df, "case")
    lien_c = find_col(df, "lien")
    dob_c = find_col(df, "dob", "birth")
    jobs = []
    for _, row in df.iterrows():
        case = clean_cell(row[case_c]) if case_c else ""
        lien = clean_cell(row[lien_c]) if lien_c else ""
        dob = clean_cell(row[dob_c]) if dob_c else ""
        if case or lien:
            jobs.append({"case": case.upper(), "lien": lien, "dob": dob})
    return jobs


def read_upload(up):
    up.seek(0)
    if up.name.lower().endswith(".csv"):
        return pd.read_csv(up, dtype=str)
    return pd.read_excel(up, dtype=str)


def template_xlsx():
    buf = io.BytesIO()
    pd.DataFrame({"EAMS Case": ["ADJ8692953", "ADJ9919684"],
                  "Lien Reservation": ["0012747328", "0013334490"],
                  "DOB": ["", ""]}).to_excel(buf, index=False)
    return buf.getvalue()


def results_xlsx(df):
    buf = io.BytesIO()
    df.to_excel(buf, index=False)
    return buf.getvalue()


# ---------------- Display helpers ----------------
def with_details(df):
    df = df.copy()
    cases = st.session_state.cases
    for key, col in DETAIL_FIELDS:
        df[col] = df["EAMS Case Number"].map(lambda c, k=key: cases.get(c, {}).get(k, ""))
    doi = df["EAMS Case Number"].map(lambda c: cases.get(c, {}).get("DOI", ""))
    df["DOI"] = doi.where(doi != "", df["DOI"])
    return df


def arrange(df):
    cols = [c for c in DISPLAY_ORDER if c in df.columns]
    rest = [c for c in df.columns if c not in cols]
    return df[cols + rest]


def to_amount(series):
    return pd.to_numeric(series.astype(str).str.replace(r"[^0-9.]", "", regex=True),
                         errors="coerce")


def store_run(run):
    st.session_state.failures = run.failures
    st.session_state.notes = run.notes
    st.session_state.abort = run.abort
    for key, row in run.status.items():
        st.session_state.status[key] = row
    for i in sorted(run.dfs):
        st.session_state.history = pd.concat(
            [st.session_state.history, run.dfs[i][2]], ignore_index=True
        ).drop_duplicates()


# ======================= DASHBOARD =======================
st.set_page_config(page_title="EAMS Dashboard", layout="wide")
st.title("EAMS Lien Reservation & Case Dashboard")
st.info("Cloud mode: requester details sidebar mein enter karein. EAMS ke actual form labels agar match na hon to screenshot ke mutabiq selector mapping update karni hogi.")

for key, default in (("history", pd.DataFrame()), ("cases", {}), ("status", {}),
                     ("failures", []), ("notes", []), ("abort", False)):
    if key not in st.session_state:
        st.session_state[key] = default

with st.sidebar:
    st.header("EAMS Requester Information")
    st.caption(
        "Apni authorized requester information enter karein. "
        "Ye details EAMS ke requester form mein fill karne ki koshish hongi."
    )
    requester = {
        "First Name": st.text_input("First Name", key="req_first"),
        "Last Name": st.text_input("Last Name", key="req_last"),
        "Organization": st.text_input("Organization / Company", key="req_org"),
        "Address": st.text_input("Address", key="req_address"),
        "City": st.text_input("City", key="req_city"),
        "State": st.text_input("State", key="req_state"),
        "ZIP": st.text_input("ZIP Code", key="req_zip"),
        "Phone": st.text_input("Phone", key="req_phone"),
        "Email": st.text_input("Email", key="req_email"),
    }
    st.divider()
    mode = st.radio("Case details kaise nikalein", [MODE_SATH, MODE_ALAG])
    n_tabs = st.slider(
        "Tabs (ek saath kitne)", 1, 3, 1,
        help="Zyada tabs se speed barh sakti hai, lekin EAMS session issue ho sakta hai."
    )
    skip_done = st.checkbox("Pehle se fetch hui rows skip karo", value=True)
    pad = st.checkbox("Lien number 10 digit tak 0 se bharo", value=True)

st.subheader("Numbers add karein")
tab_excel, tab_manual = st.tabs(["Excel upload", "Manual (multiple)"])

with tab_excel:
    st.caption("Excel/CSV mein columns: EAMS Case, Lien Reservation (optional: DOB). "
               "DOB sirf aap ki file ka hota hai, website se nahi aata.")
    up = st.file_uploader("File upload karein", type=["xlsx", "xls", "csv"])
    st.download_button("Sample template download", template_xlsx(), "eams_template.xlsx")
    if up is not None:
        try:
            preview = read_upload(up)
            st.write(f"{len(preview)} rows mili:")
            st.dataframe(preview.head(10), use_container_width=True, hide_index=True)
        except Exception as e:
            st.error(f"File nahi parhi ja saki: {e}")

with tab_manual:
    st.caption("Jitni rows chahein add karein (neeche + se), ya Excel se seedha paste karein.")
    base_df = pd.DataFrame({"EAMS Case": ["", "", ""], "Lien Reservation": ["", "", ""]})
    manual_df = st.data_editor(base_df, num_rows="dynamic", use_container_width=True,
                               key="manual_editor")

if st.button("Search", type="primary"):
    jobs = df_to_jobs(manual_df)
    if up is not None:
        try:
            jobs += df_to_jobs(read_upload(up))
        except Exception as e:
            st.error(f"Excel error: {e}")

    done_set = set()
    if skip_done and not st.session_state.history.empty:
        done_set = set(st.session_state.history["Searched"])

    tasks, seen, skipped = [], set(), 0
    for idx, j in enumerate(jobs):
        if j["lien"]:
            kind = "Lien Reservation"
            q = j["lien"].zfill(10) if (pad and j["lien"].isdigit()) else j["lien"]
        else:
            kind, q = "EAMS Case", j["case"]
        if (kind, q) in seen:
            continue
        seen.add((kind, q))
        if q in done_set:
            skipped += 1
            continue
        tasks.append(("lien", idx, q, kind, j["dob"]))

    sync_cases = (mode == MODE_SATH)
    if sync_cases:
        # Jin rows mein sirf EAMS Case hai, unki detail lookup foran shuru ho jati hai
        tasks += [("case", t[2]) for t in list(tasks) if t[0] == "lien" and t[3] == "EAMS Case"]

    if not jobs:
        st.warning("Kam az kam ek EAMS Case ya Lien Reservation number daalein.")
    elif not tasks:
        st.info(f"Sab {skipped} rows pehle se fetch ho chuki hain. "
                "Dobara chalana ho to sidebar mein 'skip' band karein ya History saaf karein.")
    else:
        if skipped:
            st.caption(f"{skipped} rows pehle se fetch thi, skip ki gayi.")
        run = Run(st.session_state.cases)
        run.bar = st.progress(0, text="Shuru...")
        try:
            asyncio.run(execute(tasks, n_tabs, sync_cases, run, requester))
        except Exception as e:
            st.error(f"Error: {e}")
        store_run(run)

# ---------------- Alag mode: details button ----------------
if mode == MODE_ALAG and not st.session_state.history.empty:
    missing = [c for c in st.session_state.history["EAMS Case Number"].unique()
               if c and not has_details(st.session_state.cases, c)]
    if st.button(f"Case details nikalo ({len(missing)} cases)", disabled=not missing):
        run = Run(st.session_state.cases)
        run.bar = st.progress(0, text="Shuru...")
        try:
            asyncio.run(execute([("case", c) for c in missing], n_tabs, False, run, requester))
        except Exception as e:
            st.error(f"Error: {e}")
        store_run(run)
        st.rerun()

# ---------------- Notes / status / failures ----------------
if st.session_state.abort:
    st.warning("Session khatam ho gaya (website ne requester form dobara maangi). "
               "Chrome mein form bharein, Next dabayein, phir Search dabayein. "
               "Jo ho chuka hai woh save hai aur skip hoga.")

for note in st.session_state.notes:
    st.caption(note)

if st.session_state.status:
    with st.expander(f"Search status ({len(st.session_state.status)} numbers)", expanded=False):
        stat_df = pd.DataFrame(list(st.session_state.status.values()))
        st.dataframe(stat_df, use_container_width=True, hide_index=True)
        nf = stat_df[stat_df["Natija"] != "OK"]
        if not nf.empty:
            st.write(f"Nahi mile: {len(nf)}")

if st.session_state.failures:
    with st.expander(f"Masle ki details ({len(st.session_state.failures)}) - mujhe bhej dein",
                     expanded=True):
        for name, info in st.session_state.failures[:15]:
            st.markdown(f"**{name}**: {info.get('reason', '')}")
            st.write(info.get("url", ""))
            if info.get("trace"):
                st.write(info["trace"])
            if info.get("shot"):
                st.image(info["shot"])
            if info.get("text"):
                st.text(info["text"])

# ---------------- Saare results + download ----------------
h = st.session_state.history
if not h.empty:
    st.divider()
    st.header("Saare results")
    hd = arrange(with_details(h))
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Total records", len(hd))
    c2.metric("Unique cases", hd["EAMS Case Number"].nunique())
    c3.metric("Total Lien Amount", f"${to_amount(hd['Lien Amount']).sum():,.2f}")
    c4.metric("PAID", int((hd["Lien Fee Status"].str.upper() == "PAID").sum()))
    c5.metric("Employer khali", int((hd["Employer"] == "").sum()))
    st.dataframe(hd, use_container_width=True, hide_index=True)
    d1, d2, d3 = st.columns(3)
    d1.download_button("Excel download", results_xlsx(hd), "eams_results.xlsx")
    d2.download_button("CSV download", hd.to_csv(index=False).encode("utf-8"),
                       "eams_results.csv", "text/csv")
    if d3.button("History saaf karein"):
        for k, v in (("history", pd.DataFrame()), ("cases", {}), ("status", {}),
                     ("failures", []), ("notes", []), ("abort", False)):
            st.session_state[k] = v
        st.rerun()