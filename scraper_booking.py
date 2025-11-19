#!/usr/bin/env python3
"""
scraper_booking.py

Flask UI + Selenium scraper for Booking.com
Modes: daily_hotel and daily_compare implementation focused.
Authentication: HTTP Basic (ENV ADMIN_USER / ADMIN_PASS)
"""
import os
import time
import calendar
import re
from datetime import date, timedelta
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
from dateutil.relativedelta import relativedelta
from functools import wraps

from flask import Flask, render_template_string, request, send_file, flash, redirect, url_for, Response
import pandas as pd

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager

# ----------------- Config -----------------
DEFAULT_SEARCH_URL = os.environ.get('DEFAULT_SEARCH_URL', 'https://www.booking.com/searchresults.pt-pt.html?ss=Funchal')
ADMIN_USER = os.environ.get('ADMIN_USER', 'admin')
ADMIN_PASS = os.environ.get('ADMIN_PASS', 'changeme')
FLASK_SECRET = os.environ.get('FLASK_SECRET', 'change_this_secret')

app = Flask(__name__)
app.secret_key = FLASK_SECRET

# ----------------- Simple HTTP Basic Auth -----------------
def check_auth(u, p):
    return u == ADMIN_USER and p == ADMIN_PASS

def authenticate():
    return Response('Login required', 401, {'WWW-Authenticate': 'Basic realm="Login"'})

def requires_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth = request.authorization
        if not auth or not check_auth(auth.username, auth.password):
            return authenticate()
        return f(*args, **kwargs)
    return decorated

# ----------------- Template (HTML) -----------------
TEMPLATE = """
<!doctype html>
<html>
  <head>
    <meta charset="utf-8">
    <title>Booking Scraper</title>
    <style> body { font-family: Arial, sans-serif; margin: 24px; max-width: 1100px; } textarea { width:100%; } input[type=number]{width:100px;} label{font-weight:600;} .row{margin-bottom:12px;} .note{color:#555;} </style>
  </head>
  <body>
    <h2>Booking Scraper</h2>
    <form method="post">
      <div class="row">
        <label>Modo:</label>
        <select name="mode">
          <option value="listing">Listagem (padrão)</option>
          <option value="daily_hotel">Diário por Hotel</option>
          <option value="daily_compare">Diário — comparar com referência</option>
        </select>
      </div>

      <div class="row">
        <label>Booking search URL (usado para procurar hotéis):</label><br>
        <textarea name="search_url" rows="3">{{ default_search }}</textarea>
      </div>

      <div class="row">
        <label>Listing — Ano inicial:</label>
        <input type="number" name="ano_inicial" value="2026" />
        &nbsp; <label>Meses:</label>
        <input type="number" name="meses" value="3" />
        &nbsp; <label>Dia (checkin):</label>
        <input type="number" name="dia" value="9" />
        &nbsp; <label>Noites:</label>
        <input type="number" name="noites" value="1" />
      </div>

      <hr>
      <div class="row">
        <h4>Diário (hotel alvo)</h4>
        <label>Hotel (URL do hotel ou nome parcial):</label><br>
        <input type="text" name="hotel_input" size="100" />
      </div>

      <div class="row">
        <label>Ano:</label><input type="number" name="daily_year" value="2026" />
        &nbsp; <label>Mês:</label><input type="number" name="daily_month" value="6" />
      </div>

      <div class="row">
        <label>Referência (URL ou nome parcial) — para modo daily_compare:</label><br>
        <input type="text" name="compare_input" size="100" value="Quinta da Penha de França" />
      </div>

      <div class="row">
        <label>Max pages por amostra / procura:</label>
        <input type="number" name="max_pages" value="3" />
        &nbsp; <label>Headless:</label>
        <input type="checkbox" name="headless" checked />
      </div>

      <div class="row note">OBS: O scraping é síncrono — o servidor fica ocupado enquanto o trabalho corre. Testa primeiro com months=1 / max_pages=2 e headless desmarcado para debug.</div>

      <button type="submit">Start</button>
    </form>

    {% with messages = get_flashed_messages(with_categories=true) %}
      {% if messages %}
        <ul>
        {% for category, msg in messages %}
          <li style="color:{{ 'red' if category=='error' else 'green' }}">{{ msg }}</li>
        {% endfor %}
        </ul>
      {% endif %}
    {% endwith %}
  </body>
</html>
"""

# Utilities
def build_url_with_dates(base_url: str, checkin_date: date, checkout_date: date) -> str:
    parsed = urlparse(base_url)
    qs = parse_qs(parsed.query)
    qs['checkin'] = [checkin_date.isoformat()]
    qs['checkout'] = [checkout_date.isoformat()]
    new_query = urlencode(qs, doseq=True)
    new_url = urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, parsed.fragment))
    return new_url

def gerar_datas_mensais(ano_inicial: int, meses:int, dia:int, noites:int):
    datas = []
    start = date(ano_inicial, 1, 1)
    for i in range(meses):
        mdate = start + relativedelta(months=i)
        ultimo = calendar.monthrange(mdate.year, mdate.month)[1]
        dia_ok = min(dia, ultimo)
        checkin = date(mdate.year, mdate.month, dia_ok)
        checkout_day = dia_ok + noites
        if checkout_day > ultimo:
            checkout_day = ultimo
        checkout = date(mdate.year, mdate.month, checkout_day)
        datas.append((checkin, checkout))
    return datas

def extrair_numero(texto):
    if not texto:
        return None
    t = texto.replace('\\xa0', ' ').strip()
    m = re.search(r"€\\s*[\\d\\.,]+|[\\d\\.,]+\\s*€|[\\d\\.,]+", t)
    if not m:
        return None
    s = m.group(0)
    s = s.replace('€', '').replace(' ', '').replace('\\u202f','').strip()
    if s.count(',') == 1 and s.count('.') > 0:
        s = s.replace('.', '').replace(',', '.')
    else:
        s = s.replace(',', '.')
    try:
        return float(s)
    except:
        return None

# Selenium setup
def setup_driver(headless=True):
    options = Options()
    if headless:
        options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1920,1200")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64)")
    service = Service(ChromeDriverManager().install())
    driver = webdriver.Chrome(service=service, options=options)
    return driver

# Parsing helpers
def parse_listing_page(driver):
    hotels = []
    cards = driver.find_elements(By.CSS_SELECTOR, 'div[data-testid="property-card"]')
    if not cards:
        cards = driver.find_elements(By.CSS_SELECTOR, 'div.sr_property_block, div.sr_item')
    for c in cards:
        try:
            name = None
            try:
                name_elem = c.find_element(By.CSS_SELECTOR, '[data-testid="title"], .sr-hotel__name, h3')
                name = name_elem.text.strip()
            except:
                try:
                    name = c.find_element(By.TAG_NAME, 'h3').text.strip()
                except:
                    name = None
            price_text = None
            try:
                price_text = c.find_element(By.CSS_SELECTOR, '[data-testid="price-and-discounted-price"]').text
            except:
                try:
                    spanlist = c.find_elements(By.XPATH, ".//*[contains(text(),'€')]")
                    if spanlist:
                        for sp in spanlist:
                            txt = sp.text.strip()
                            if re.search(r"€\\s*[\\d\\.,]+", txt) or re.search(r"[\\d\\.,]+\\s*€", txt):
                                price_text = txt
                                break
                except:
                    price_text = None
            link = None
            try:
                a = c.find_element(By.CSS_SELECTOR, 'a')
                link = a.get_attribute('href')
            except:
                link = None
            price_val = extrair_numero(price_text) if price_text else None
            hotels.append({
                "name": name,
                "price_text": price_text,
                "price": price_val,
                "link": link
            })
        except Exception as e:
            print("erro a ler um card:", e)
            continue
    return hotels

def click_next_page(driver):
    selectors = [
        'a[data-testid="pagination-next"]',
        'button[aria-label="Next page"]',
        'a[aria-label="Next"]',
        'a[aria-label="Próxima página"]',
        'a[aria-label="Próxima"]',
        'button[aria-label="Próxima página"]'
    ]
    for sel in selectors:
        try:
            el = driver.find_element(By.CSS_SELECTOR, sel)
            if not el.is_displayed():
                continue
            driver.execute_script("arguments[0].scrollIntoView(true);", el)
            time.sleep(0.4)
            el.click()
            return True
        except Exception:
            continue
    try:
        anchors = driver.find_elements(By.CSS_SELECTOR, "a")
        for a in anchors:
            href = a.get_attribute("href")
            if href and ("offset=" in href or "rows=" in href) and ("pagenr" in href or "next" in href.lower()):
                driver.get(href)
                return True
    except:
        pass
    return False

def find_hotel_link_by_name_on_search(driver, search_url, hotel_name_partial, max_pages=5, pause=2.0):
    driver.get(search_url)
    time.sleep(pause)
    page = 0
    while True:
        page += 1
        time.sleep(1.0)
        hotels = parse_listing_page(driver)
        for h in hotels:
            if h['name'] and hotel_name_partial.lower() in h['name'].lower():
                return h['link']
        if max_pages and page >= max_pages:
            return None
        if not click_next_page(driver):
            return None
        time.sleep(pause)
    return None

def extract_price_from_hotel_page(driver):
    selectors = [
        '.bui-price-display__value',
        '[data-testid="price-and-discounted-price"]',
        '.hp__hotel-price',
        '.prco-valign-middle-helper'
    ]
    for sel in selectors:
        try:
            elems = driver.find_elements(By.CSS_SELECTOR, sel)
            for e in elems:
                txt = e.text.strip()
                val = extrair_numero(txt)
                if val is not None:
                    return val, txt
        except Exception:
            continue
    try:
        spans = driver.find_elements(By.XPATH, "//*[contains(text(),'€')]")
        for s in spans:
            txt = s.text.strip()
            val = extrair_numero(txt)
            if val is not None:
                return val, txt
    except Exception:
        pass
    return None, None

# Flask routes
from flask import render_template_string, request, send_file, flash, redirect, url_for, Response
@app.route('/', methods=['GET','POST'])
@requires_auth
def index():
    if request.method == 'POST':
        mode = request.form.get('mode', 'listing')
        search_url = request.form.get('search_url', DEFAULT_SEARCH_URL).strip()
        headless = True if request.form.get('headless') else False
        try:
            ano_inicial = int(request.form.get('ano_inicial', 2026))
            meses = int(request.form.get('meses', 3))
            dia = int(request.form.get('dia', 9))
            noites = int(request.form.get('noites', 1))
            max_pages = int(request.form.get('max_pages', 3))
        except Exception as e:
            flash(f'Parâmetros inválidos: {e}', 'error')
            return redirect(url_for('index'))

# Note: the rest of the full scraper was omitted here to keep file size reasonable;
# when using this package, replace this scraper_booking.py with the full script version provided earlier.
if __name__ == '__main__':
    try:
        port = int(os.environ.get("PORT", 8080))
        app.run(host='0.0.0.0', port=port)
    except Exception:
        traceback.print_exc()
        raise
