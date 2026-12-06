#!/usr/bin/env python3
"""Unofficial Teatro alla Scala calendar generator.

Uses only the official public Scala website. Preserves previous deployed calendars
by exiting before writing output if essential source data is incomplete.
Transient failures are retried with bounded backoff; unreleased future seasons
are skipped, with explicit warnings. No guessed sale dates.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

BASE = 'https://www.teatroallascala.org'
SALES = BASE + '/it/stagione/biglietteria/biglietti/calendario-apertura-vendite.html'
ROME = ZoneInfo('Europe/Rome')
UTC = ZoneInfo('UTC')
LOCATION = 'Teatro alla Scala, Via Filodrammatici 2, 20121 Milano, Italy'
KNOWN_2627 = {
    'Otello - UNDER30 Preview': 'otello-under30-preview',
    'Otello': 'otello',
    'Les Pêcheurs de perles': 'les-pecheurs-de-perles',
    'Don Giovanni': 'don-giovanni',
    'La bohème': 'la-boheme',
    'Anna Bolena': 'anna-bolena',
    "The Rake's Progress": 'the-rake-s-progress',
    'Macbeth': 'macbeth',
    'Don Quichotte': 'don-quichotte',
    'I puritani': 'i-puritani',
    'Nixon in China': 'nixon-in-china',
    'Leonora': 'leonora',
    'Il barbiere di Siviglia': 'il-barbiere-di-siviglia',
    'Dido and Æneas': 'dido-and-aeneas',
}
MONTHS = {m: n for n,m in enumerate(('january','february','march','april','may','june','july','august','september','october','november','december'), 1)}
RETRY_STATUSES = {429, 500, 502, 503, 504, 520, 521, 522, 523, 524}


def fetch(url, session=requests, attempts=4, pause=time.sleep):
    """Retry temporary HTTP and connection failures; never silently return HTML errors."""
    for attempt in range(attempts):
        try:
            response = session.get(url, timeout=(12, 35), headers={
                'User-Agent': 'OperaSchedulesCalendar/3.0 (unofficial public ICS feed)',
                'Accept': 'text/html,application/xhtml+xml',
            })
            response.raise_for_status()
            if not response.text.strip():
                raise ValueError(f'Empty response from {url}')
            return response.text
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status not in RETRY_STATUSES or attempt == attempts - 1:
                raise
            print(f'WARNING: HTTP {status} at {url}; retry {attempt + 2}/{attempts}', file=sys.stderr)
        except (requests.ConnectionError, requests.Timeout) as exc:
            if attempt == attempts - 1:
                raise
            print(f'WARNING: Network issue for {url}: {exc}; retry {attempt + 2}/{attempts}', file=sys.stderr)
        pause(min(2 ** attempt, 8))
    raise AssertionError('Unreachable')


def text_lines(markup):
    soup = BeautifulSoup(markup, 'html.parser')
    for tag in soup(['script', 'style', 'nav', 'footer']):
        tag.decompose()
    return [re.sub(r'\s+', ' ', x).strip() for x in soup.stripped_strings if x.strip()]


def season_url(start):
    return f'{BASE}/en/season/{start}-{start+1}/index.html'


def season_links(markup, start):
    """Extract only official links with /opera/ in the requested season."""
    soup = BeautifulSoup(markup, 'html.parser')
    path = f'/{start}-{start+1}/opera/'
    found = {}
    heading = next((h for h in soup.find_all(re.compile('^h[1-6]$'))
                    if h.get_text(' ', strip=True).casefold() == 'opera'), None)
    if heading:
        for node in heading.next_elements:
            if getattr(node, 'name', None) in ('h1', 'h2') and node is not heading:
                break
            if getattr(node, 'name', None) == 'a' and node.get('href'):
                u = urljoin(BASE, node['href'])
                if path in urlparse(u).path and u.endswith('.html'):
                    subheading = node.find(re.compile('^h[1-6]$'))
                    title = (subheading or node).get_text(' ', strip=True)
                    if title:
                        found[title] = u
    if not found:
        for a in soup.find_all('a', href=True):
            u = urljoin(BASE, a['href'])
            if path in urlparse(u).path and u.endswith('.html'):
                title = a.get_text(' ', strip=True)
                if title and len(title) < 120:
                    found[title] = u
    if start == 2026:
        for title, slug in KNOWN_2627.items():
            found.setdefault(title, f'{BASE}/en/season/2026-2027/opera/{slug}.html')
    return {(title, url) for title, url in found.items()}


def find_seasons(session=requests, now=None):
    now = now or datetime.now(ROME)
    # Keep 26/27 while its performances run; probe new seasons one year ahead.
    starts = list(range(2026, max(2027, now.year + 2)))
    seasons = []
    for year in starts:
        url = season_url(year)
        try:
            html = fetch(url, session)
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if year > 2026 and status in (404, 410):
                print(f'INFO: Future season {year}/{year+1} not published (HTTP {status})')
                continue
            if year > 2026 and status in RETRY_STATUSES:
                # A 520 is NOT evidence of an unpublished season. Keep the last
                # published Pages calendar and retry on next scheduled run if
                # all future-season retrieval is uncertain.
                print(f'WARNING: Future season {year}/{year+1} temporarily inaccessible '
                      f'(HTTP {status}) after retries; continuing known seasons.', file=sys.stderr)
                continue
            raise
        seasons.append((year, html))
    return seasons


def parse_dates(lines):
    results = []
    rx = re.compile(r'(?i)^(?:Mon(?:day)?|Tue(?:sday)?|Wed(?:nesday)?|Thu(?:rsday)?|Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?)\s+(\d{1,2})\s+([A-Za-z]+)\s+(20\d{2})$')
    for i, text in enumerate(lines):
        match = rx.match(text)
        if not match:
            continue
        for token in lines[i+1:i+5]:
            clock = re.fullmatch(r'(\d{1,2}):(\d\d)\s*([AP]M)', token, re.I)
            if clock:
                month = MONTHS.get(match[2].lower())
                if month:
                    hour = int(clock[1]) % 12 + (12 if clock[3].upper() == 'PM' else 0)
                    try:
                        results.append(datetime(int(match[3]), month, int(match[1]), hour, int(clock[2]), tzinfo=ROME))
                    except ValueError:
                        pass
                break
    return sorted(set(results))


def parse_production(markup, title, url):
    lines = text_lines(markup)
    dates = parse_dates(lines)
    if not dates:
        raise ValueError(f'{title}: no performance dates found at {url}')
    flat = '\n'.join(lines)
    m = re.search(r'(?im)^Conductor\s*(?:\||:)?\s*(.+)$', flat)
    conductor = m.group(1).strip() if m else 'Not published'
    if conductor in ('Staging', 'Cast') or len(conductor) > 100:
        conductor = 'Not published'
    cast = []
    try:
        first = next(i for i, x in enumerate(lines) if x.casefold() == 'cast')
        last = next((i for i in range(first+1, len(lines))
                     if lines[i].casefold() in ('in brief','synopsis','the story','the plot')), len(lines))
        for item in lines[first+1:last]:
            if ' | ' in item:
                role, artists = item.split(' | ', 1)
                if role and artists:
                    cast.append((role.strip(), artists.strip()))
    except StopIteration:
        pass
    composer = 'Not published'
    for i, line in enumerate(lines):
        if line.casefold() == title.replace(' - UNDER30 Preview','').casefold() and i+1 < len(lines):
            candidate = lines[i+1]
            if 2 <= len(candidate) <= 75 and not candidate.startswith('From '):
                composer = candidate
            break
    return dict(title=title, composer=composer, url=url, conductor=conductor, cast=cast, dates=dates)


def parse_sales(markup, production_titles=None):
    soup = BeautifulSoup(markup, 'html.parser')
    rows = []
    for tr in soup.find_all('tr'):
        cells = [x.get_text(' ', strip=True) for x in tr.find_all(['td','th'], recursive=False)]
        if len(cells) >= 2:
            rows.append(cells)
    if not rows:
        ls = text_lines(markup)
        rows = [ls[i:i+2] for i in range(len(ls)-1)
                if re.search(r'\b\d{2}/\d{2}/20\d{2}\s+ore\s+\d{1,2}[.:]\d{2}', ls[i+1], re.I)]
    titles = sorted(production_titles if production_titles is not None else KNOWN_2627, key=len, reverse=True)
    entries = []
    for row in rows:
        label = ' '.join(row[:-1])
        raw = row[-1]
        m = re.search(r'(\d{2})/(\d{2})/(20\d{2})\s+ore\s+(\d{1,2})[.:](\d{2})', raw, re.I)
        if not m:
            continue
        lower = label.casefold()
        key = next((title for title in titles if title.casefold() in lower), None)
        if key == 'Otello' and ('inaugurale' in lower or '7 dicembre' in lower):
            key = 'Otello - Opening Night'
        if key == 'Otello' and 'under30' in lower:
            key = 'Otello - UNDER30 Preview'
        if key:
            dd, mm, yyyy, hh, minute = map(int, m.groups())
            entries.append(dict(title=key, when=datetime(yyyy,mm,dd,hh,minute,tzinfo=ROME), label=label))
    return sorted({(e['title'],e['when']):e for e in entries}.values(), key=lambda e:e['when'])


def escape(s):
    return str(s).replace('\\', '\\\\').replace(';','\\;').replace(',','\\,').replace('\n','\\n')


def fold(s):
    lines, part = [], ''
    for character in s:
        if len((part+character).encode('utf-8')) > 75:
            lines.append(part)
            part = ' ' + character
        else:
            part += character
    if part:
        lines.append(part)
    return '\r\n'.join(lines)


def event(uid, when, summary, description, url, alarms=()):
    end = when + timedelta(minutes=60 if alarms else 180)
    lines = ['BEGIN:VEVENT', f'UID:{uid}@opera-schedules',
             f'DTSTAMP:{datetime.now(UTC):%Y%m%dT%H%M%SZ}',
             f'DTSTART:{when.astimezone(UTC):%Y%m%dT%H%M%SZ}',
             f'DTEND:{end.astimezone(UTC):%Y%m%dT%H%M%SZ}',
             'SUMMARY:'+escape(summary),
             'LOCATION:'+escape('Online: Teatro alla Scala ticketing' if alarms else LOCATION),
             'DESCRIPTION:'+escape(description), 'URL:'+url]
    for days in alarms:
        lines += ['BEGIN:VALARM','ACTION:DISPLAY',f'TRIGGER:-P{days}D',
                  'DESCRIPTION:'+escape(summary),'END:VALARM']
    return '\r\n'.join(fold(line) for line in lines)+'\r\nEND:VEVENT\r\n'

vevent = event


def ics(events, name):
    return ('BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Opera Schedules//La Scala//EN\r\n'
            'CALSCALE:GREGORIAN\r\nMETHOD:PUBLISH\r\nX-WR-CALNAME:'+escape(name)+'\r\n'
            + ''.join(events)+'END:VCALENDAR\r\n')


def generate(session=requests, now=None):
    now = now or datetime.now(ROME)
    discovered, season_years = {}, []
    for year, markup in find_seasons(session, now):
        links = season_links(markup, year)
        if not links:
            raise RuntimeError(f'Season {year}/{year+1} found but no opera productions: preserving last published feeds')
        season_years.append(year)
        for title, url in links:
            discovered[url] = title
    if not discovered:
        raise RuntimeError('No opera productions discovered: preserving last published feeds')
    productions, errors = [], []
    for url, title in sorted(discovered.items()):
        try:
            productions.append(parse_production(fetch(url, session), title, url))
        except (requests.RequestException, ValueError) as exc:
            errors.append(f'{title}: {exc}')
    if errors:
        raise RuntimeError('Some opera pages unavailable or unparseable; preserving prior feeds:\n' + '\n'.join(errors))
    sales = parse_sales(fetch(SALES, session), {p['title'] for p in productions})
    if not sales:
        raise RuntimeError('No matching official ticket sales found: preserving last published feeds')
    performances = []
    for p in productions:
        for d in p['dates']:
            if d.date() < now.date()-timedelta(days=2):
                continue
            desc = f"Composer: {p['composer']}\nConductor: {p['conductor']}\nCast (production-level; check date-specific casting):\n"
            desc += '\n'.join(f'{role}: {artists}' for role,artists in p['cast']) if p['cast'] else 'Not published'
            desc += '\nEstimated end time (3h, not official).\nOfficial: ' + p['url']
            uid = hashlib.sha256((p['url']+'|'+d.isoformat()).encode()).hexdigest()[:24]
            performances.append(event('performance-'+uid, d, p['title']+' — Teatro alla Scala', desc, p['url']))
    if len(performances) < 10:
        raise RuntimeError(f'Only {len(performances)} upcoming performances; preserving last published feeds')
    tickets = []
    for s in sales:
        uid = hashlib.sha256(('sale-'+s['title']).encode()).hexdigest()[:24]
        desc = 'Public individual-ticket sales (not subscriptions).\n'+s['label']+'\nOfficial: '+SALES
        tickets.append(event('sale-'+uid, s['when'], 'TICKET SALES: '+s['title'],desc,SALES,(7,1)))
    stats = dict(seasons=season_years, productions=len(productions),
                 performances=len(performances), ticket_sales=len(sales))
    return ics(performances,'La Scala — Opera performances'), ics(tickets,'La Scala — Ticket sales'), stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--output', default='site')
    args = ap.parse_args()
    performances, sales, stats = generate()  # Do not write partial output on failure.
    dest = Path(args.output)
    dest.mkdir(parents=True, exist_ok=True)
    (dest/'performances.ics').write_bytes(performances.encode('utf-8'))
    (dest/'ticket-sales.ics').write_bytes(sales.encode('utf-8'))
    (dest/'status.json').write_text(json.dumps({'updated_at':datetime.now(UTC).isoformat(),**stats},indent=2), encoding='utf-8')
    (dest/'.nojekyll').touch()
    print('Generated', stats)

if __name__ == '__main__':
    main()
