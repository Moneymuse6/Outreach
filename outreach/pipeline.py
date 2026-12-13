#!/usr/bin/env python3
"""Lean job-outreach pipeline: funded companies -> worldwide-remote jobs -> contact -> email.

Flow per run:  replies -> discover -> contact+draft -> send (auto) -> digest to yourself.
LinkedIn is NOT automated (against LinkedIn's terms); you get a daily queue instead.
"""
import csv
import datetime as dt
import email
import imaplib
import json
import os
import random
import re
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.utils import make_msgid, formatdate
from pathlib import Path
from urllib.parse import quote

import feedparser
import requests
import yaml

ROOT = Path(__file__).parent
CFG = yaml.safe_load((ROOT / "config.yaml").read_text())
PROFILE = (ROOT / "profile.md").read_text()
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
LEADS = DATA / "leads.csv"
SUPPRESS = DATA / "suppression.txt"
ENV = os.environ.get
MODE = ENV("MODE", "review")  # review | auto
UA = {"User-Agent": "Mozilla/5.0 (job-outreach-pipeline)"}
FIELDS = ["id", "created", "source", "company", "title", "job_url", "funding_headline",
          "funding_date", "contact_name", "contact_first", "contact_title", "contact_email",
          "linkedin_search", "subject", "body", "fu1", "fu2", "linkedin_note",
          "status", "stage", "last_sent", "msgid", "note"]
# status: drafted | sent | replied | stopped | done | skipped | no_contact

today = dt.date.today()


# ------------------------------------------------------------------ storage
def load():
    if not LEADS.exists():
        return []
    with LEADS.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def save(rows):
    with LEADS.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)


def suppressed():
    return set(SUPPRESS.read_text().split()) if SUPPRESS.exists() else set()


def suppress(addr):
    with SUPPRESS.open("a") as f:
        f.write(addr.lower() + "\n")


# ------------------------------------------------------------------ AI helpers
_anthropic = None


def ask(model, system, user, max_tokens=900):
    """Uses any OpenAI-compatible API if LLM_BASE_URL is set (Gemini, Groq, OpenRouter...), else Anthropic."""
    base = ENV("LLM_BASE_URL")
    if base:
        model = ENV("LLM_MODEL_DRAFT" if model == CFG["model_draft"] else "LLM_MODEL_CLASSIFY") or model
        for attempt in range(4):
            r = requests.post(base.rstrip("/") + "/chat/completions", timeout=90,
                              headers={"Authorization": f"Bearer {ENV('LLM_API_KEY')}"},
                              json={"model": model, "max_tokens": max_tokens, "temperature": 0.4,
                                    "messages": [{"role": "system", "content": system},
                                                 {"role": "user", "content": user}]})
            if r.status_code == 429:  # free-tier rate limit: wait and retry
                time.sleep(20 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()["choices"][0]["message"]["content"]
        raise RuntimeError("LLM rate-limited")
    global _anthropic
    if _anthropic is None:
        from anthropic import Anthropic
        _anthropic = Anthropic()
    r = _anthropic.messages.create(model=model, max_tokens=max_tokens, system=system,
                                   messages=[{"role": "user", "content": user}])
    return r.content[0].text


def ask_json(model, system, user, max_tokens=900):
    for attempt in range(2):
        t = ask(model, system, user, max_tokens)
        m = re.search(r"\{.*\}", t, re.S)
        try:
            return json.loads(m.group(0))
        except Exception:
            continue
    raise ValueError("model did not return valid JSON")


def strip_html(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()


# ------------------------------------------------------------------ 1. funding news
FUND_RE = re.compile(r"\b(raise[sd]?|funding|seed|series [a-d]|backed|investment)\b", re.I)


def funding_news():
    cutoff = dt.datetime.utcnow() - dt.timedelta(days=CFG["funding_window_days"])
    out = []
    for url in CFG["funding_feeds"]:
        try:
            for e in feedparser.parse(url).entries:
                title = e.get("title", "")
                if not FUND_RE.search(title):
                    continue
                ts = e.get("published_parsed")
                d = dt.datetime(*ts[:6]) if ts else dt.datetime.utcnow()
                if d >= cutoff:
                    out.append((title, d.date().isoformat()))
        except Exception as ex:
            print("feed error", url, ex)
    return out


def match_funding(company, news):
    name = re.sub(r"\b(inc|llc|ltd|labs|hq|co|corp)\.?$", "", company.lower()).strip()
    if len(name) < 3:
        return None
    pat = re.compile(r"\b" + re.escape(name) + r"\b")
    for title, d in news:
        if pat.search(title.lower()):
            return title, d
    return None


# ------------------------------------------------------------------ 2. remote jobs (free APIs)
def remotive_jobs():
    jobs = []
    for kw in CFG["target_keywords"]:
        try:
            r = requests.get("https://remotive.com/api/remote-jobs", params={"search": kw},
                             headers=UA, timeout=30).json()
            for j in r.get("jobs", []):
                jobs.append({"source": "remotive", "id": f"remotive-{j['id']}",
                             "company": j["company_name"], "title": j["title"], "url": j["url"],
                             "location": j.get("candidate_required_location", ""),
                             "description": strip_html(j.get("description"))})
        except Exception as ex:
            print("remotive error", ex)
    return jobs


def remoteok_jobs():
    jobs = []
    try:
        r = requests.get("https://remoteok.com/api", headers=UA, timeout=30).json()
        for j in r:
            if not isinstance(j, dict) or "position" not in j:
                continue
            jobs.append({"source": "remoteok", "id": f"remoteok-{j['id']}",
                         "company": j.get("company", ""), "title": j["position"],
                         "url": j.get("url", ""), "location": j.get("location", ""),
                         "description": strip_html(j.get("description"))})
    except Exception as ex:
        print("remoteok error", ex)
    return jobs


def classify(job):
    system = ("You screen remote job posts. Reply with JSON only: "
              '{"worldwide": bool, "role_match": bool, "reason": str}. '
              "worldwide=true ONLY if the post clearly allows working from anywhere in the world, "
              f"or specifically from {CFG['candidate_location']}. Posts restricted to the US, EU, "
              "UK, specific timezones or countries (not including the candidate) are false. "
              f"role_match=true if the job fits: {CFG['target_role_description']}.")
    user = (f"Title: {job['title']}\nCompany: {job['company']}\nLocation field: {job['location']}\n"
            f"Description: {job['description'][:3000]}")
    try:
        return ask_json(CFG["model_classify"], system, user, 200)
    except Exception as ex:
        return {"worldwide": False, "role_match": False, "reason": f"classify error {ex}"}


def discover(rows):
    seen_ids = {r["id"] for r in rows}
    seen_cos = {r["company"].lower() for r in rows}
    news = funding_news()
    print(f"{len(news)} recent funding headlines")
    kws = [k.lower() for k in CFG["target_keywords"]]
    new = []
    for j in remotive_jobs() + remoteok_jobs():
        if len(new) >= CFG["daily_new_leads"]:
            break
        co = j["company"].strip()
        if not co or j["id"] in seen_ids or co.lower() in seen_cos:
            continue
        if not any(k in j["title"].lower() for k in kws):
            continue
        f = match_funding(co, news)
        if not f:
            continue
        v = classify(j)
        row = dict.fromkeys(FIELDS, "")
        row.update(id=j["id"], created=str(today), source=j["source"], company=co,
                   title=j["title"], job_url=j["url"], funding_headline=f[0], funding_date=f[1],
                   stage="0", note=v.get("reason", ""))
        row["status"] = "new" if (v.get("worldwide") and v.get("role_match")) else "skipped"
        seen_ids.add(j["id"])
        seen_cos.add(co.lower())
        new.append(row)
        print(f"  {co}: {row['status']} ({v.get('reason','')[:70]})")
    return new


# ------------------------------------------------------------------ 3. contact (Hunter)
ROLE_SCORE = [("founder", 10), ("ceo", 9), ("cto", 8), ("head of", 8), ("vp", 7), ("director", 6),
              ("recruit", 7), ("talent", 7), ("people", 5), ("hiring", 7), ("design", 6),
              ("product", 4), ("engineering", 4)]


def find_contact_hunter(company):
    key = ENV("HUNTER_API_KEY")
    if not key:
        return None
    try:
        r = requests.get("https://api.hunter.io/v2/domain-search",
                         params={"company": company, "limit": 10, "api_key": key},
                         timeout=30).json()
        best, best_s = None, 0
        for e in r.get("data", {}).get("emails", []):
            if e.get("type") != "personal" or e.get("confidence", 0) < 70 or not e.get("first_name"):
                continue
            pos = (e.get("position") or "").lower()
            s = sum(w for k, w in ROLE_SCORE if k in pos)
            if s > best_s:
                best, best_s = e, s
        return best
    except Exception as ex:
        print("hunter error", ex)
        return None



def find_contact_apollo(company):
    key = ENV("APOLLO_API_KEY")
    if not key:
        return None
    h = {"X-Api-Key": key, "Content-Type": "application/json", "Cache-Control": "no-cache"}
    base = "https://api.apollo.io/api/v1"
    try:
        r = requests.post(f"{base}/mixed_companies/search", headers=h, timeout=30,
                          json={"q_organization_name": company, "per_page": 1}).json()
        orgs = r.get("organizations") or r.get("accounts") or []
        domain = orgs[0].get("primary_domain") if orgs else None
        if not domain:
            return None
        titles = ["founder", "co-founder", "ceo", "cto", "head of product", "vp product",
                  "head of talent", "recruiter", "talent acquisition", "head of people"]
        r = requests.post(f"{base}/mixed_people/api_search", headers=h, timeout=30,
                          json={"q_organization_domains_list": [domain], "person_titles": titles,
                                "per_page": 10}).json()
        best, best_s = None, 0
        for p in r.get("people", []):
            s = sum(w for k, w in ROLE_SCORE if k in (p.get("title") or "").lower())
            if s > best_s:
                best, best_s = p, s
        if not best:
            return None
        m = requests.post(f"{base}/people/match", headers=h, timeout=30,
                          json={"id": best["id"], "reveal_personal_emails": False}).json()
        person = m.get("person") or {}
        if not person.get("email") or person.get("email_status") != "verified":
            return None
        return {"first_name": person.get("first_name"), "last_name": person.get("last_name"),
                "position": person.get("title"), "value": person["email"]}
    except Exception as ex:
        print("apollo error", ex)
        return None

def find_contact(company):
    if ENV("CONTACT_PROVIDER", "hunter") == "apollo":
        return find_contact_apollo(company)
    return find_contact_hunter(company)


# ------------------------------------------------------------------ 4. drafting
DRAFT_SYSTEM = f"""You write short, honest cold emails for a job seeker. Rules:
- Use ONLY facts from the candidate profile below. Never invent achievements, metrics, or claim to have used the company's product.
- The only company facts you may cite are the funding headline and job title provided.
- Plain, warm, specific. No hype, no buzzwords, no exclamation marks. Email body under 110 words.
- Start the email with "Hi <first name>,". No placeholders or brackets anywhere. No signature (added automatically).
- Mention the funding naturally in one clause, name the open role, give ONE relevant achievement, ask a low-friction question.
- fu1 = 2-3 sentence nudge. fu2 = 1-2 sentence polite last note.
- linkedin_note = connection note under 280 characters.
Return JSON only: {{"subject","body","fu1","fu2","linkedin_note"}}.

CANDIDATE PROFILE:
{PROFILE}"""


def draft(row):
    user = (f"Contact: {row['contact_name']} ({row['contact_title']}) at {row['company']}\n"
            f"First name: {row['contact_first']}\nOpen role: {row['title']}\n"
            f"Funding headline ({row['funding_date']}): {row['funding_headline']}")
    return ask_json(CFG["model_draft"], DRAFT_SYSTEM, user, 1200)


def valid(d, row):
    try:
        body = d["body"]
        ok = all(isinstance(d.get(k), str) and d[k].strip() for k in ("subject", "body", "fu1", "fu2", "linkedin_note"))
        ok &= not re.search(r"\[[^\]]*\]|\{[^}]*\}|<[^>]+>", " ".join(d.values()))
        ok &= body.startswith("Hi " + row["contact_first"])
        ok &= row["company"].lower() in body.lower()
        ok &= len(body.split()) <= 140 and len(d["linkedin_note"]) <= 295
        return bool(ok)
    except Exception:
        return False


# ------------------------------------------------------------------ 5. sending / replies
def footer():
    return (f"\n\n--\n{CFG['sender_name']}\n{CFG['profile_link']}\n"
            "Not relevant? Reply \"stop\" and I won't email again.")


def smtp_send(to, subject, body, in_reply_to=None):
    me = ENV("GMAIL_ADDRESS")
    m = EmailMessage()
    m["From"] = f"{CFG['sender_name']} <{me}>"
    m["To"] = to
    m["Subject"] = subject
    m["Date"] = formatdate(localtime=True)
    mid = make_msgid(domain=me.split("@")[1])
    m["Message-ID"] = mid
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
        m["References"] = in_reply_to
    m.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as s:
        s.login(me, ENV("GMAIL_APP_PASSWORD"))
        s.send_message(m)
    return mid


def notify(text):
    tok, chat = ENV("TELEGRAM_BOT_TOKEN"), ENV("TELEGRAM_CHAT_ID")
    if tok and chat:
        requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                      data={"chat_id": chat, "text": text}, timeout=20)
    else:
        smtp_send(ENV("GMAIL_ADDRESS"), "Outreach alert", text)


def check_replies(rows):
    if not (ENV("GMAIL_ADDRESS") and ENV("GMAIL_APP_PASSWORD")):
        return
    waiting = [r for r in rows if r["status"] == "sent"]
    if not waiting:
        return
    try:
        M = imaplib.IMAP4_SSL("imap.gmail.com")
        M.login(ENV("GMAIL_ADDRESS"), ENV("GMAIL_APP_PASSWORD"))
        M.select("INBOX")
        for r in waiting:
            _, data = M.search(None, "FROM", f'"{r["contact_email"]}"')
            ids = data[0].split()
            if not ids:
                continue
            _, msg = M.fetch(ids[-1], "(RFC822)")
            m = email.message_from_bytes(msg[0][1])
            text = ""
            for part in m.walk():
                if part.get_content_type() == "text/plain":
                    text = part.get_payload(decode=True).decode(errors="ignore")[:500]
                    break
            if re.search(r"\b(stop|unsubscribe|remove me|not interested)\b", text, re.I):
                r["status"] = "stopped"
                suppress(r["contact_email"])
            else:
                r["status"] = "replied"
                notify(f"Reply from {r['contact_name']} at {r['company']} ({r['title']}):\n\n{text[:300]}")
        M.logout()
    except Exception as ex:
        print("imap error", ex)


def days_since(s):
    return (today - dt.date.fromisoformat(s)).days if s else 0


def send_due(rows):
    """Send initial emails and follow-ups, up to the daily cap. Returns list of sent descriptions."""
    cap, sent, block = CFG["daily_send_cap"], [], suppressed()
    d1, d2 = CFG["followup_days"]
    for r in rows:
        if len(sent) >= cap:
            break
        if r["contact_email"].lower() in block:
            continue
        stage = int(r["stage"] or 0)
        try:
            if r["status"] == "drafted":
                mid = smtp_send(r["contact_email"], r["subject"], r["body"] + footer())
                r.update(status="sent", stage="1", last_sent=str(today), msgid=mid)
                sent.append(f"initial -> {r['contact_name']} @ {r['company']}")
            elif r["status"] == "sent" and stage == 1 and days_since(r["last_sent"]) >= d1:
                smtp_send(r["contact_email"], "Re: " + r["subject"], r["fu1"] + footer(), r["msgid"])
                r.update(stage="2", last_sent=str(today))
                sent.append(f"follow-up 1 -> {r['contact_name']} @ {r['company']}")
            elif r["status"] == "sent" and stage == 2 and days_since(r["last_sent"]) >= d2:
                smtp_send(r["contact_email"], "Re: " + r["subject"], r["fu2"] + footer(), r["msgid"])
                r.update(stage="3", status="done", last_sent=str(today))
                sent.append(f"follow-up 2 -> {r['contact_name']} @ {r['company']}")
            else:
                continue
        except Exception as ex:
            print("send error", r["company"], ex)
            r["note"] = f"send error: {ex}"
            continue
        time.sleep(random.uniform(*CFG["send_delay_seconds"]))
    return sent


# ------------------------------------------------------------------ 6. digest + LinkedIn queue
def li_link(row):
    q = f"{row['company']} {row['contact_name'] or 'hiring manager'}"
    return "https://www.linkedin.com/search/results/people/?keywords=" + quote(q)


def digest(rows, new_rows, sent):
    lines = [f"MODE: {MODE}", ""]
    if sent:
        lines += ["SENT TODAY:"] + [f" - {s}" for s in sent] + [""]
    if new_rows:
        lines += ["NEW DRAFTS" + (" (NOT sent - review mode)" if MODE != "auto" else "") + ":", ""]
        for r in new_rows:
            lines += [f"## {r['company']} | {r['title']} | {r['job_url']}",
                      f"Funding: {r['funding_headline']}",
                      f"To: {r['contact_name']} <{r['contact_email']}> ({r['contact_title']})",
                      f"Subject: {r['subject']}", r["body"], ""]
    queue = [r for r in rows if r["status"] in ("drafted", "sent") and r["linkedin_note"]
             and r["created"] == str(today)]
    if queue:
        lines += ["LINKEDIN QUEUE (paste & send yourself, ~5 min):", ""]
        for r in queue:
            lines += [f"- {r['contact_name']} @ {r['company']}: {li_link(r)}", f"  Note: {r['linkedin_note']}"]
    if len(lines) > 2:
        smtp_send(ENV("GMAIL_ADDRESS"), f"Outreach digest {today}", "\n".join(lines))


# ------------------------------------------------------------------ main
def main():
    rows = load()
    check_replies(rows)

    new_rows = discover(rows)
    drafted = []
    for r in new_rows:
        if r["status"] != "new":
            continue
        c = find_contact(r["company"])
        if not c or c["value"].lower() in suppressed():
            r["status"] = "no_contact"
            continue
        r.update(contact_name=f"{c['first_name']} {c.get('last_name') or ''}".strip(),
                 contact_first=c["first_name"], contact_title=c.get("position") or "",
                 contact_email=c["value"])
        r["linkedin_search"] = li_link(r)
        try:
            d = draft(r)
        except Exception as ex:
            r["status"], r["note"] = "skipped", f"draft error {ex}"
            continue
        if not valid(d, r):
            r["status"], r["note"] = "skipped", "draft failed validation"
            continue
        r.update(subject=d["subject"], body=d["body"], fu1=d["fu1"], fu2=d["fu2"],
                 linkedin_note=d["linkedin_note"], status="drafted")
        drafted.append(r)
    rows += new_rows

    sent = send_due(rows) if MODE == "auto" else []
    save(rows)
    if ENV("GMAIL_ADDRESS") and ENV("GMAIL_APP_PASSWORD"):
        digest(rows, drafted, sent)
    print(f"done: {len(drafted)} drafted, {len(sent)} sent")


if __name__ == "__main__":
    main()
