"""Turn a VIAC 3a transaction export into CSV files Portfolio Performance can import.

Typical use, with the zip produced by viac_capture.js:

    py viac_to_pp.py viac_export.zip

Or with files you collected by hand (transactions.json + a pdfs folder):

    py viac_to_pp.py

Run  py viac_to_pp.py --help  for all options.
"""

import argparse
import bisect
import csv
import json
import os
import re
import shutil
import sys
import zipfile
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime

import pymupdf  # PyMuPDF

HERE = os.path.dirname(os.path.abspath(__file__))
ALL_SECURITIES_XML = os.path.join(HERE, 'data', 'pp_all_viac_securities.xml')

# PP matches a security by ISIN before it looks at the name, so the ISIN column is
# what makes renamed funds (and an old and a new fund sharing a name) import right.
CSV_FIELDNAMES = ['Date', 'Type', 'Value', 'Security Name', 'ISIN', 'Transaction Currency',
                  'Shares', 'Exchange Rate', 'Gross Amount', 'Currency Gross Amount', 'Note']

# VIAC books a fund merger as two zero-amount entries sharing one document number.
FUSION_OLD = 'FUSION_FONDS_RESET'
FUSION_NEW = 'FUSION_NEW_FONDS'

# Key of the buffered-only value that write_csvs turns into the two forex columns.
PENDING_FOREX = '_forex'

# Words that introduce the number of shares / the exchange rate in a VIAC PDF.
RE_SHARES = re.compile(r'(?:Kauf|Buy|Verkauf|Sell|Achat|Vente|Acquisto|Vendita)\n(\d+\.\d+)')
RE_FX = re.compile(r'(?:Exchange rate|Umrechnungskurs|Taux de change|Tasso di cambio) '
                   r'([A-Z]{3})/([A-Z]{3}) (\d+\.\d+)\n')
RE_ISIN = re.compile(r'ISIN.{0,8}([A-Z0-9]{12})', re.DOTALL)
# A position in a fund merger PDF: share count, fund name, ISIN - the same layout in
# every language. Shares taken out are negative, shares added positive.
RE_POSITION = re.compile(r'(-?\d+\.\d+)\n[^\n]+\nISIN:\s*([A-Z]{2}[A-Z0-9]{10})')


# --------------------------------------------------------------------- output --
class Out:
    """Console output that degrades gracefully when colours are unavailable."""

    def __init__(self, color=True):
        self.color = color
        self.problems = []

    def _c(self, text, code):
        return '\033[{}m{}\033[0m'.format(code, text) if self.color else text

    def info(self, msg):
        print(msg)

    def good(self, msg):
        print(self._c(msg, '1;32'))

    def warn(self, msg, remember=True):
        print(self._c('Warning: ' + msg, '1;33'))
        if remember:
            self.problems.append(('warning', msg))

    def error(self, msg, remember=True):
        print(self._c('Error: ' + msg, '1;31'))
        if remember:
            self.problems.append(('error', msg))


def enable_ansi():
    """Turn on ANSI escape handling in the legacy Windows console."""
    if os.name != 'nt':
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        # 7 == STD_OUTPUT_HANDLE, 0x0004 == ENABLE_VIRTUAL_TERMINAL_PROCESSING
        return bool(kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7))
    except Exception:
        return False


# ----------------------------------------------------------------- pdf reading --
class PdfIndex:
    """Finds and parses the buy/sell/merger PDFs, caching what it read between runs."""

    def __init__(self, folder, out, cache_path=None):
        self.folder = folder
        self.out = out
        self.cache_path = cache_path
        self.cache = {}
        self.files = []
        self.hits = 0
        self.parsed = 0

        if folder and os.path.isdir(folder):
            for root, _dirs, names in os.walk(folder):
                for name in names:
                    if name.lower().endswith('.pdf'):
                        self.files.append((name, os.path.join(root, name)))

        if cache_path and os.path.isfile(cache_path):
            try:
                with open(cache_path, 'r', encoding='utf-8') as fh:
                    self.cache = json.load(fh)
            except (ValueError, OSError):
                self.cache = {}

    def save_cache(self):
        if not self.cache_path:
            return
        try:
            with open(self.cache_path, 'w', encoding='utf-8') as fh:
                json.dump(self.cache, fh)
        except OSError:
            pass

    def _find_file(self, document_number):
        for name, path in self.files:
            if document_number in name:
                return path
        return None

    def lookup(self, document_number):
        """Return (shares, exchange_rate, isin, currency) or raise FileNotFoundError."""
        path = self._find_file(document_number)
        if path is None:
            raise FileNotFoundError(document_number)

        stat = os.stat(path)
        cached = self.cache.get(document_number)
        if cached and cached.get('size') == stat.st_size and cached.get('mtime') == int(stat.st_mtime):
            self.hits += 1
            return cached['shares'], cached['rate'], cached['isin'], cached['currency']

        shares, rate, isin, currency = self._parse(path, document_number)
        self.parsed += 1
        self.cache[document_number] = {
            'shares': shares, 'rate': rate, 'isin': isin, 'currency': currency,
            'size': stat.st_size, 'mtime': int(stat.st_mtime), 'file': os.path.basename(path),
        }
        return shares, rate, isin, currency

    def lookup_fusion(self, document_number):
        """Return (old ISIN, shares out, new ISIN, shares in) from a fund merger PDF,
        or None when there is no such PDF or it cannot be read."""
        path = self._find_file(document_number)
        if path is None:
            return None
        key = 'fusion:' + document_number
        stat = os.stat(path)
        cached = self.cache.get(key)
        if cached and cached.get('size') == stat.st_size and cached.get('mtime') == int(stat.st_mtime):
            self.hits += 1
            return tuple(cached['result']) if cached['result'] else None

        with pymupdf.open(path) as document:
            text = ''.join(page.get_text() for page in document)
        positions = [(float(shares), isin) for shares, isin in RE_POSITION.findall(text)]
        taken = [p for p in positions if p[0] < 0]
        added = [p for p in positions if p[0] > 0 and taken and p[1] != taken[0][1]]
        result = None
        if len(taken) == 1 and len(added) == 1:
            result = (taken[0][1], -taken[0][0], added[0][1], added[0][0])
        else:
            self.out.error('{} ({}): the fund merger PDF exists but its share counts could not '
                           'be read from it.'.format(document_number, os.path.basename(path)))
        self.parsed += 1
        self.cache[key] = {'result': result, 'size': stat.st_size, 'mtime': int(stat.st_mtime),
                           'file': os.path.basename(path)}
        return result

    def _parse(self, path, document_number):
        shares = ''
        exchange_rate = ''
        isin = ''
        currency = ''

        with pymupdf.open(path) as document:
            for page in document:
                text = page.get_text()

                match = RE_SHARES.search(text)
                if match:
                    shares = match.group(1)

                match = RE_FX.search(text)
                if match:
                    currency = match.group(2)
                    # VIAC quotes CHF per unit of the foreign currency; PP wants the inverse.
                    exchange_rate = '{:3.8f}'.format(1 / float(match.group(3)))

                match = RE_ISIN.search(text)
                if match:
                    isin = match.group(1)

        if len(shares) < 2:
            self.out.error('{} ({}): the PDF exists but the number of shares could not be '
                           'read from it.'.format(document_number, os.path.basename(path)))
        return shares, exchange_rate, isin, currency


# ------------------------------------------------------------ transaction pass --
class Converter:
    def __init__(self, pdfs, out, out_dir, prices=None):
        self.pdfs = pdfs
        self.out = out
        self.out_dir = out_dir
        self.prices = prices or PriceBook()
        self.securities = {}
        self.missing_pdfs = []
        self.unknown_types = Counter()
        self.accounts = []          # (account_id, portfolio rows, account rows)
        self.written = []
        # Prices and exchange rates carry over between portfolios; share counts do not.
        self.last_ex_rate = {}
        self.last_curr = {}
        self.last_price = {}

    def process_account(self, account_id, transactions):
        # Share counts are per VIAC portfolio: each one becomes its own PP securities account.
        holding = {}
        cancellations = [t for t in transactions if t.get('type') == 'DIVIDEND_CANCELLATION']
        portfolio_rows = []
        account_rows = []
        oldest_first = transactions[::-1]
        fusions_done = set()

        for index, transaction in enumerate(oldest_first):
            kind = transaction.get('type')
            if kind == 'DIVIDEND_CANCELLATION':
                continue
            if kind == 'DIVIDEND' and self._is_cancelled(transaction, cancellations):
                continue
            if kind in (FUSION_OLD, FUSION_NEW):
                document = transaction.get('documentNumber')
                if document not in fusions_done:
                    fusions_done.add(document)
                    portfolio_rows.extend(self._fusion(document, oldest_first, index, holding))
                continue

            row = new_row(transaction.get('valueDate', ''), '',
                          round(abs(transaction.get('amountInChf', 0)), 8))

            if kind in ('CONTRIBUTION', 'PURCHASE'):
                # PURCHASE is a contribution VIAC books for an earlier tax year.
                row['Type'] = 'Deposit'
            elif kind == 'DIVIDEND':
                self._dividend(row, transaction)
            elif kind in ('TRADE_BUY', 'TRADE_SELL'):
                self._trade(row, transaction, holding)
            elif kind == 'INTEREST':
                row['Type'] = 'Interest'
            elif kind == 'FEE_CHARGE':
                row['Type'] = 'Fees'
            else:
                self.unknown_types[kind] += 1
                continue

            if kind in ('TRADE_BUY', 'TRADE_SELL'):
                portfolio_rows.append(row)
                if kind == 'TRADE_SELL':
                    dust = self._dust_row(row, holding)
                    if dust is not None:
                        portfolio_rows.append(dust)
            else:
                account_rows.append(row)

        self.accounts.append((account_id, portfolio_rows, account_rows))

    def write_csvs(self, security_currency=None):
        """Write the buffered rows.

        security_currency maps a VIAC security name onto the currency the security
        has in Portfolio Performance.
        """
        security_currency = security_currency or {}
        isin_of = self.isin_by_name()
        self.written = []
        for account_id, portfolio_rows, account_rows in self.accounts:
            portfolio_path = os.path.join(self.out_dir,
                                          '{}_PortfolioTransaction.csv'.format(account_id))
            account_path = os.path.join(self.out_dir,
                                        '{}_AccountTransaction.csv'.format(account_id))
            for path, rows in ((portfolio_path, portfolio_rows), (account_path, account_rows)):
                with open(path, 'w', newline='') as fh:
                    writer = csv.DictWriter(fh, fieldnames=CSV_FIELDNAMES)
                    writer.writeheader()
                    for row in rows:
                        writer.writerow(self._finish_row(row, isin_of, security_currency))
            self.written.append((account_id, portfolio_path, len(portfolio_rows),
                                 account_path, len(account_rows)))

    def isin_by_name(self):
        """VIAC security name -> ISIN, leaving out names VIAC uses for several ISINs."""
        names = Counter(name for name, _currency in self.securities.values())
        return {name: isin for isin, (name, _currency) in self.securities.items()
                if names[name] == 1}

    @staticmethod
    def _finish_row(row, isin_of, security_currency):
        """Turn a buffered row into the record that goes into the CSV file."""
        name = row['Security Name']
        forex = row.get(PENDING_FOREX)
        row = {key: value for key, value in row.items() if key != PENDING_FOREX}

        if forex is not None:
            # VIAC pays the dividend in CHF. PP books it only when the CSV also gives
            # the amount in the currency of the security, which PP converts back with
            # a rate it derives itself. A fund that PP quotes in CHF needs no columns.
            currency, rate = forex
            in_portfolio = security_currency.get(name, currency)
            gross = round(float(row['Value']) * rate, 2)
            if in_portfolio == currency and currency != 'CHF' and gross > 0:
                row['Gross Amount'] = gross
                row['Currency Gross Amount'] = currency

        if name and not row['ISIN']:
            row['ISIN'] = isin_of.get(name, '')
        return row

    @staticmethod
    def _is_cancelled(transaction, cancellations):
        """A dividend that a cancellation reversed within 30 days.

        VIAC books the cancellation with the opposite sign of the dividend.
        One cancellation reverses exactly one dividend. This function removes
        the cancellation that it matches, so it never matches a second time.
        """
        try:
            when = datetime.strptime(transaction['valueDate'], '%Y-%m-%d')
        except (KeyError, ValueError):
            return False
        for cancellation in cancellations:
            try:
                cancelled_on = datetime.strptime(cancellation['valueDate'], '%Y-%m-%d')
            except (KeyError, ValueError):
                continue
            if cancellation.get('description') != transaction.get('description'):
                continue
            reversed_amount = -cancellation.get('amountInChf', 0)
            if (abs(reversed_amount - transaction.get('amountInChf', 0)) < 1e-6
                    and abs((when - cancelled_on).days) <= 30):
                cancellations.remove(cancellation)
                return True
        return False

    def _dividend(self, row, transaction):
        name = transaction.get('description', '')
        row['Type'] = 'Dividend'
        row['Security Name'] = name
        # PP needs the gross amount in the currency of the security. Only write_csvs
        # knows that currency, so keep the estimate here and let it decide.
        rate = self.last_ex_rate.get(name, '')
        currency = self.last_curr.get(name, '')
        if rate and currency:
            row[PENDING_FOREX] = (currency, float(rate))

    def _trade(self, row, transaction, holding):
        name = transaction.get('description', '')
        row['Security Name'] = name
        row['Type'] = 'Sell' if transaction['type'] == 'TRADE_SELL' else 'Buy'

        try:
            shares, exchange_rate, isin, currency = self.pdfs.lookup(transaction['documentNumber'])
            if isin and isin not in self.securities:
                self.securities[isin] = (name, currency)
            row['ISIN'] = isin
            row['Shares'] = shares
            row['Exchange Rate'] = exchange_rate
            self.last_ex_rate[name] = exchange_rate
            self.last_curr[name] = currency
            if shares and float(shares) != 0:
                self.last_price[name] = row['Value'] / float(shares)
        except (FileNotFoundError, KeyError):
            self.missing_pdfs.append({
                'date': transaction.get('valueDate', ''),
                'kind': row['Type'],
                'name': name,
                'amount': transaction.get('amountInChf', 0),
                'document': transaction.get('documentNumber', '?'),
            })

        if row['Shares'] != '':
            n_shares = round(float(row['Shares']), 3)
        elif row['Type'] == 'Sell':
            n_shares = 0            # unknown: keep the consistency check from firing
        else:
            n_shares = 999999999    # unknown: keep the consistency check from firing

        if row['Type'] == 'Sell':
            holding[name] = holding.get(name, 0) - n_shares
        else:
            holding[name] = holding.get(name, 0) + n_shares

    def _dust_row(self, row, holding):
        """After a sell, book away any leftover fraction of a share.

        VIAC rounds the share counts it prints, so a position that was fully sold can
        be left holding a few thousandths of a share. PP would carry that forever.
        """
        name = row['Security Name']
        left = holding.get(name, 0)
        price = self.last_price.get(name, 0)
        if not (left <= -0.0009 or (left >= 0.0009 and left * price < 5)):
            return None

        dust = new_row(row['Date'], 'Delivery (Outbound)', '0.01', name,
                       'Virtual transfer during VIAC data import to compensate rounding error')
        dust['ISIN'] = row['ISIN']
        dust['Shares'] = round(left, 3)
        dust['Exchange Rate'] = row['Exchange Rate']
        holding[name] = left - dust['Shares']
        if dust['Shares'] < 0:
            dust['Shares'] *= -1
            dust['Type'] = 'Delivery (Inbound)'
        return dust

    def _fusion(self, document, oldest_first, index, holding):
        """Book a fund merger as the old fund delivered out and the new one delivered in.

        The share counts come from the merger PDF. Without it they are worked out:
        the old position is known from the trades so far, and a merger keeps the
        value, so the new count follows from both funds' prices on the merger date
        (from the price histories, or the first trade of the new fund).
        """
        halves = {t.get('type'): t for t in oldest_first
                  if t.get('documentNumber') == document}
        old, new = halves.get(FUSION_OLD), halves.get(FUSION_NEW)
        if old is None or new is None:
            self.unknown_types['incomplete ' + FUSION_OLD + '/' + FUSION_NEW] += 1
            return []

        date = old.get('valueDate', '')
        old_name = old.get('description', '')
        new_name = new.get('description', '')
        old_isin = self.isin_by_name().get(old_name, '')
        shares = round(holding.get(old_name, 0), 3)

        # The first trade of the new fund gives its ISIN, currency and a CHF price.
        new_isin, new_currency, trade_price = '', '', None
        for later in oldest_first[index + 1:]:
            if (later.get('description') == new_name
                    and later.get('type') in ('TRADE_BUY', 'TRADE_SELL')):
                try:
                    later_shares, _rate, new_isin, new_currency = \
                        self.pdfs.lookup(later['documentNumber'])
                    if later_shares and float(later_shares):
                        trade_price = abs(later.get('amountInChf', 0)) / float(later_shares)
                except (FileNotFoundError, KeyError, ValueError):
                    pass
                break

        from_pdf = self.pdfs.lookup_fusion(document)
        if from_pdf:
            old_isin, pdf_shares, new_isin, new_shares = from_pdf
            # The trades add up VIAC's rounded share counts, so the import may hold a
            # thousandth less or more. Take out what it holds, so nothing is left over.
            if abs(pdf_shares - shares) > 0.01:
                self.out.warn('fund merger {} on {}: VIAC took out {} shares of "{}", but the '
                              'imported trades add up to {}.'.format(document, date, pdf_shares,
                                                                    old_name, shares))
            if shares <= 0:
                shares = pdf_shares
        if shares <= 0:
            self.out.warn('fund merger {} on {}: "{}" -> "{}", but no shares of the old fund '
                          'are held - nothing booked.'.format(document, date, old_name, new_name))
            return []
        if new_isin and new_isin not in self.securities:
            self.securities[new_isin] = (new_name, new_currency)

        old_price_chf = self.last_price.get(old_name)
        old_quote = self.prices.on(old_isin, date)
        new_quote = self.prices.on(new_isin, date)
        old_currency = self.last_curr.get(old_name, '')
        if old_quote and old_currency in ('', 'CHF'):
            old_price_chf = old_quote

        exact = bool(from_pdf or (old_quote and new_quote and old_currency == new_currency))
        if not from_pdf:
            if exact:
                new_shares = shares * old_quote / new_quote
            elif old_price_chf and trade_price:
                new_shares = shares * old_price_chf / trade_price
            else:
                new_shares = None
        value = round(shares * old_price_chf, 2) if old_price_chf else 0.01

        note = 'Fund merger {} -> {}'.format(old_name, new_name)
        out_row = new_row(date, 'Delivery (Outbound)', value, old_name, note)
        out_row['ISIN'] = old_isin
        out_row['Shares'] = shares
        out_row['Exchange Rate'] = self.last_ex_rate.get(old_name, '')
        in_row = new_row(date, 'Delivery (Inbound)', value, new_name, note)
        in_row['ISIN'] = new_isin

        holding[old_name] = 0
        if new_shares is None:
            self.out.error('fund merger {} on {}: no PDF and no price for "{}", so its share '
                           'count is unknown. Add the PDF {}.pdf, or fill in the Shares of the '
                           'Delivery (Inbound) on that date by hand.'
                           .format(document, date, new_name, document))
            holding[new_name] = holding.get(new_name, 0) + 999999999  # silence the dust check
        else:
            in_row['Shares'] = round(new_shares, 3)
            holding[new_name] = holding.get(new_name, 0) + in_row['Shares']
            self.last_price[new_name] = value / new_shares
            if not exact:
                in_row['Note'] += ' (share count estimated)'
                self.out.warn('fund merger on {}: {} shares of "{}" became an estimated {} '
                              'shares of "{}" (from the price of its first trade). Add the PDF '
                              '{}.pdf for the exact count - viac_capture.js fetches it.'
                              .format(date, shares, old_name, in_row['Shares'], new_name,
                                      document))
        self.last_ex_rate.setdefault(new_name, self.last_ex_rate.get(old_name, ''))
        self.last_curr.setdefault(new_name, new_currency)
        return [out_row, in_row]


def new_row(date, kind, value, name='', note=''):
    row = dict.fromkeys(CSV_FIELDNAMES, '')
    row.update({'Date': date, 'Type': kind, 'Value': value, 'Security Name': name,
                'Transaction Currency': 'CHF', 'Note': note})
    return row


class PriceBook:
    """Daily closing prices by ISIN, from the portfolio and from this tool's database."""

    def __init__(self, *roots):
        self.series = {}
        for root in roots:
            if root is None:
                continue
            for security in real_securities(root):
                isin = security.findtext('isin')
                if not isin or isin in self.series:
                    continue            # the first root (the portfolio) wins
                points = sorted((p.get('t'), int(p.get('v')) / 1e8)
                                for p in security.iterfind('./prices/price'))
                if points:
                    self.series[isin] = points

    def on(self, isin, date, max_days=7):
        """The last price on or before date, if there is one at most max_days old."""
        points = self.series.get(isin)
        if not points or not date:
            return None
        i = bisect.bisect_right(points, (date, float('inf'))) - 1
        if i < 0:
            return None
        when, price = points[i]
        try:
            age = (datetime.strptime(date, '%Y-%m-%d') - datetime.strptime(when, '%Y-%m-%d')).days
        except ValueError:
            return None
        return price if age <= max_days else None


# -------------------------------------------------------------- portfolio xml --
def real_securities(root):
    """The actual securities, not the empty <security reference=.../> stubs that
    every transaction in the file uses to point back at one."""
    container = root.find('./securities')
    return list(container) if container is not None else []


def find_security_by_isin(root, isin):
    for security in real_securities(root):
        node = security.find('isin')
        if node is not None and node.text == isin:
            return security
    return None


def currencies_by_isin(root):
    out = {}
    for security in real_securities(root):
        isin = security.findtext('isin')
        currency = security.findtext('currencyCode')
        if isin and currency:
            out.setdefault(isin, currency)
    return out


def load_database(out):
    """This tool's own copy of the VIAC funds, with their price histories."""
    try:
        return ET.parse(ALL_SECURITIES_XML).getroot()
    except (OSError, ET.ParseError) as exc:
        out.error('could not read {}: {}'.format(ALL_SECURITIES_XML, exc))
        return None


def build_currency_map(portfolio_root, database_root, securities):
    """Map each VIAC security name onto the currency it has in Portfolio Performance.

    A fund can trade in USD and still be quoted in CHF, so the currency in the VIAC
    PDF is only the last resort. The portfolio itself decides first, then this
    tool's own database, which is what the import adds for a security you do not
    hold yet.
    """
    from_portfolio = currencies_by_isin(portfolio_root) if portfolio_root is not None else {}
    from_database = currencies_by_isin(database_root) if database_root is not None else {}

    currency_of = {}
    for isin, (name, viac_currency) in securities.items():
        currency_of[name] = (from_portfolio.get(isin)
                             or from_database.get(isin)
                             or viac_currency)
    return currency_of


def update_portfolio_xml(portfolio_xml, tree, root, database_root, securities, out,
                         backup=True):
    """Copy the securities VIAC uses (with their price history) into the PP file."""
    container = root.find('./securities')
    if container is None:
        out.error('{} does not look like a Portfolio Performance XML export '
                  '(no <securities> element).'.format(portfolio_xml))
        return

    added = 0
    present = 0
    unknown = []

    for isin, (name, currency) in sorted(securities.items()):
        if find_security_by_isin(root, isin) is not None:
            present += 1                  # already there; the CSVs match it by ISIN
            continue

        known = None if database_root is None else find_security_by_isin(database_root, isin)
        if known is None:
            unknown.append((isin, name, currency))
            continue

        container.append(known)
        added += 1
        out.info('  added {}  {}'.format(isin, name))

    if added:
        if backup:
            backup_path = portfolio_xml + '.viac-backup'
            if not os.path.exists(backup_path):
                shutil.copy2(portfolio_xml, backup_path)
                out.info('  backup of your original file: {}'.format(backup_path))
        tree.write(portfolio_xml, encoding='UTF-8', xml_declaration=True)
        out.good('  added {} securit{} to {}'.format(added, 'y' if added == 1 else 'ies',
                                                     portfolio_xml))
    else:
        out.info('  {} of {} securities already present, {} left untouched'
                 .format(present, len(securities), portfolio_xml))

    for isin, name, currency in unknown:
        out.error('{} "{}" ({}) is not in this tool\'s database. Add it to your securities by hand '
                  'before importing the transactions, and please report the ISIN, name and currency '
                  'on GitHub so it can be added.'.format(isin, name, currency))


# ------------------------------------------------------------------ the inputs --
def unpack_export(path, work_dir, out):
    """Extract a viac_export.zip and return (transactions.json path, pdf folder)."""
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        json_names = [n for n in names if n.lower().endswith('transactions.json')]
        if not json_names:
            out.error('{} does not contain a transactions.json.'.format(path))
            return None, None
        if os.path.isdir(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)
        archive.extractall(work_dir)
        n_pdfs = sum(1 for n in names if n.lower().endswith('.pdf'))
    out.info('Unpacked {} ({} PDFs) into {}'.format(os.path.basename(path), n_pdfs, work_dir))
    return os.path.join(work_dir, json_names[0]), work_dir


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description='Convert a VIAC 3a export into Portfolio Performance CSV files.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='Examples:\n'
               '  py viac_to_pp.py viac_export.zip\n'
               '  py viac_to_pp.py -t transactions.json -p pdfs -x portfolio.xml\n')
    parser.add_argument('export', nargs='?',
                        help='viac_export.zip from viac_capture.js, or a folder holding '
                             'transactions.json and the PDFs')
    parser.add_argument('-t', '--transactions', default='transactions.json',
                        help='transactions JSON file (default: %(default)s)')
    parser.add_argument('-p', '--pdfs', default='pdfs',
                        help='folder with the buy/sell/merger PDFs (default: %(default)s)')
    parser.add_argument('-x', '--portfolio', default='portfolio.xml',
                        help='Portfolio Performance XML export to add securities to '
                             '(default: %(default)s, skipped when absent)')
    parser.add_argument('-o', '--out', default='out',
                        help='folder for the generated CSV files (default: %(default)s)')
    # No longer needed since the CSVs carry the ISIN; still accepted so old commands work.
    parser.add_argument('--rename', '--no-rename', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--no-cache', action='store_true',
                        help='re-read every PDF instead of reusing the cached results')
    parser.add_argument('--no-color', action='store_true', help='plain output, no ANSI colours')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)

    use_color = not args.no_color and not os.environ.get('NO_COLOR') \
        and sys.stdout.isatty() and enable_ansi()
    out = Out(color=use_color)

    transactions_fn = args.transactions
    pdf_folder = args.pdfs
    out_dir = args.out
    os.makedirs(out_dir, exist_ok=True)

    from_zip = False
    if args.export:
        if zipfile.is_zipfile(args.export):
            from_zip = True
            transactions_fn, pdf_folder = unpack_export(
                args.export, os.path.join(out_dir, 'export'), out)
            if transactions_fn is None:
                return 1
        elif os.path.isdir(args.export):
            transactions_fn = os.path.join(args.export, 'transactions.json')
            pdf_folder = os.path.join(args.export, 'pdfs')
            if not os.path.isdir(pdf_folder):
                pdf_folder = args.export
        else:
            out.error('{} is neither a zip file nor a folder.'.format(args.export))
            return 1

    if not os.path.isfile(transactions_fn):
        out.error('no transactions file at "{}".'.format(transactions_fn), remember=False)
        out.info('')
        out.info('Get one the easy way: log into https://app.viac.ch, paste viac_capture.js')
        out.info('into the browser console, follow its two prompts, then run:')
        out.info('    py viac_to_pp.py viac_export.zip')
        out.info('The manual route is described in the README.')
        return 1

    with open(transactions_fn, 'r', encoding='utf-8') as fh:
        payload = json.load(fh)
    accounts = payload.get('transactions')
    if not isinstance(accounts, dict) or not accounts:
        out.error('{} has no "transactions" object in it. Did the whole response get '
                  'saved?'.format(transactions_fn), remember=False)
        return 1

    if not os.path.isdir(pdf_folder):
        out.warn('no PDF folder at "{}". Buy and sell rows will be missing their share counts '
                 'and exchange rates.'.format(pdf_folder))

    # The portfolio and the database are read first: their price histories value
    # fund mergers. Parsed once - these files run to tens of megabytes.
    portfolio_tree = portfolio_root = None
    if os.path.isfile(args.portfolio):
        try:
            portfolio_tree = ET.parse(args.portfolio)
            portfolio_root = portfolio_tree.getroot()
        except ET.ParseError as exc:
            out.error('could not read {}: {}'.format(args.portfolio, exc))
    database_root = load_database(out)

    cache_path = None if args.no_cache else os.path.join(out_dir, '.pdf_cache.json')
    pdfs = PdfIndex(pdf_folder, out, cache_path)
    converter = Converter(pdfs, out, out_dir, PriceBook(portfolio_root, database_root))

    for account_id, transactions in accounts.items():
        out.info('Portfolio {}: {} transactions'.format(account_id, len(transactions)))
        converter.process_account(account_id, transactions)
    pdfs.save_cache()

    converter.write_csvs(build_currency_map(portfolio_root, database_root, converter.securities))

    securities_csv = os.path.join(out_dir, 'securities.csv')
    with open(securities_csv, 'w', newline='') as fh:
        writer = csv.writer(fh)
        writer.writerow(['ISIN', 'VIAC Name', 'Currency'])
        for isin, (name, currency) in sorted(converter.securities.items()):
            writer.writerow([isin, name, currency])

    out.info('')
    out.good('Generated files in {}/'.format(out_dir))
    for account_id, portfolio_path, n_portfolio, account_path, n_account in converter.written:
        out.info('  {}: {} portfolio rows, {} account rows'.format(
            account_id, n_portfolio, n_account))
    out.info('  securities.csv: {} securities'.format(len(converter.securities)))
    if pdfs.hits or pdfs.parsed:
        out.info('  PDFs: {} read, {} taken from cache'.format(pdfs.parsed, pdfs.hits))

    out.info('')
    if portfolio_root is not None:
        out.info('Checking the securities in {} ...'.format(args.portfolio))
        update_portfolio_xml(args.portfolio, portfolio_tree, portfolio_root, database_root,
                             converter.securities, out)
    elif os.path.isfile(args.portfolio):
        pass                              # unreadable; already reported above
    else:
        out.info('No portfolio XML at "{}" - skipping the securities step.'.format(args.portfolio))
        out.info('In Portfolio Performance use File -> Save as -> XML, put the file here and run')
        out.info('again to get the funds including their price history. Otherwise add the')
        out.info('securities from {} by hand.'.format(securities_csv))

    # ------------------------------------------------------------- what is left --
    out.info('')
    if converter.missing_pdfs:
        out.warn('{} buy/sell transaction(s) have no PDF, so their share count and exchange rate '
                 'are missing:'.format(len(converter.missing_pdfs)), remember=False)
        for item in sorted(converter.missing_pdfs, key=lambda i: i['date']):
            out.info('    {}  {:4s}  CHF {:>10.2f}  {}  [document {}]'.format(
                item['date'], item['kind'], item['amount'], item['name'], item['document']))
        if from_zip:
            out.info('  Run viac_capture.js again to fetch them (it reports downloads it could')
            out.info('  not make), or download them by hand into a folder and point the tool at')
            out.info('  it:  py viac_to_pp.py -t {} -p <folder>'.format(transactions_fn))
        else:
            out.info('  Add those PDFs to "{}" and run again - re-running is cheap because the'
                     .format(pdf_folder))
            out.info('  PDFs already read are cached.')

    if converter.unknown_types:
        out.warn('transaction types this tool does not handle were skipped:', remember=False)
        for kind, count in converter.unknown_types.most_common():
            out.info('    {} x {}'.format(count, kind))
        out.info('  If you need these, please open a GitHub issue with an anonymised example.')

    problems = len(converter.missing_pdfs) + len(converter.unknown_types) + len(out.problems)
    out.info('')
    if problems:
        out.warn('{} thing(s) above need your attention before the import is complete.'
                 .format(problems), remember=False)
    else:
        out.good('No problems found.')
    out.info('Next: create a CHF account and a securities account per VIAC portfolio in Portfolio')
    out.info('Performance, then import the CSV files from {}/ (see the README).'.format(out_dir))
    return 0


if __name__ == '__main__':
    sys.exit(main())
